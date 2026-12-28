# Decision Log — Autonomous Serverless PR Reviewer

**Status:** Non-normative. This file records **why** the system became what it is: dated rulings, supersedes, gate outcomes, measurements, and rejected alternatives. It never defines current behavior — entries are non-binding on behavior, and the "Current truth" pointer is their only bridge to normative content.

**Authority rule (binds all docs in this repo):** on **current behavior**, `ARCHITECTURE.md` wins; on **why/history**, this file wins; on **redrive procedure** and other operations, `OPERATIONS.md` wins; on **task scope**, the retained spec task lists (`specs/001-pr-reviewer/tasks.md`, `specs/004-multi-agent-review/tasks.md`) win. Any disagreement between documents is a Needs-input question (AGENTS.md), never a silent edit. (Paths updated 2026-10-23 docs consolidation: the HLD was condensed into `ARCHITECTURE.md` and the runbooks into `OPERATIONS.md`; entries below cite the documents current when they were written.)

**Append-only discipline:** entries are never edited in place — a superseded entry is superseded by a new dated entry that names it. Entries exist only for behavior/config/accepted-risk changes and measurements; typo and wording fixes are silent. Every entry ends with a "Current truth" pointer into the HLD so a reader can jump from history to the normative statement. HLD § numbering is frozen — sections are added, never renamed or renumbered (specs and this log cite §X.Y) — so pointers stay stable; an entry written against an older HLD notes the version current at entry time when the section's content has since moved.

**Fidelity convention:** the 2026-09-11/09-12 planning-revision entries are verbatim migrations from HLD §7.2 (performed 2026-09-20, restructure PR #71); entries created during or after that migration may be enriched summaries (references expanded) — the 2026-09-20 v6.9 → v6.10 entry is the enriched one. Neither is authoritative over the HLD.

## Entry format

```text
## YYYY-MM-DD — <Title>

**Context:** <what forced the question>
**Decision:** <what was decided, by whom (ruling/gate)>
**Consequences:** <what it costs or bounds>
**Affected HLD:** §X.Y

Current truth: HLD §X.Y.
```

## 2026-09-11 — v6.1 → v6.2 — interface-contract clarifications only, zero architectural change (landed in the initial scaffold dbea837; authored pre-repository)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** canonical ingress response-contract table (§2.1); typed envelope schema with worker-side boundary validation (§2.1); `GET` response-shape validation before live-head fence (§2.3); state-record field contract incl. `ABSENT`-by-absence rule (§3.1).

Current truth: HLD §2.1, §2.3, §3.1.

## 2026-09-11 — v6.2 → v6.3 — security hardening only, zero architectural change (185e13b)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** worker SSM scope narrowed from `/pr-reviewer/*` to three explicit parameters — closes webhook-secret over-exposure contradicting §2.6 (§5.1); 1 MiB request-body cap with 413, enforced pre-decode (§2.1); Function URL CORS explicitly disabled (§5.2); CI dependency audit added to roadmap (§7.4).

Current truth: HLD §5.1, §2.1, §5.2, §7.4.

## 2026-09-11 — v6.3 → v6.4 — senior-practice completions, zero architectural change (dc34b4f)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** lease/heartbeat inconsistency resolved — lease spans claim→finalize only; review is side-effect-free and lease-free (§3.2); Model I/O contract defined and canonical marker moved to worker-injection (§2.7, §2.3 item 7, §2.8); ingress secret hydration with 30-min refresh (§2.1); repository layout & packaging with single-source shared contract (§7.1); testing & verification strategy with acceptance-mapping and pre-apply gates (§4.4); PR-flood cost-abuse documented (§5.2, failure mode 25).

Current truth: HLD §3.2, §2.7, §2.8, §2.1, §7.1, §4.4, §5.2.

## 2026-09-11 — v6.4 → v6.5 — principles-consistency pass (bc2680a)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** worker credential cache restated as warm-container state behind an injectable accessor (§2.3 item 1 ↔ §4.4); §4.4 gate wording tightened.

Current truth: HLD §2.3 item 1, §4.4.

## 2026-09-12 — v6.5 → v6.6 — three-oracle reconciliation: consistency, contracts, security operations (zero architectural change) (43861d3)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** DynamoDB write accounting corrected to ≈4 WCU per new-revision review, burst ≤ 20 WCU/s (§2.4, §4.1); lease "renewable" remnants removed everywhere (§3.2, failure mode 8, §7.2); `STALE` made derived-never-stored with the ACTIVE→CLAIMED transition made explicit (§3.1, §3.2); finalize and creation-lease conditions stated explicitly (§3.3, §3.4); reconciliation requires full pagination + exact-marker match (§3.4); envelope tightened with `envelope_version` and length bounds (§2.1); ingress rows added for signed-but-invalid bodies (§2.1); LLM error contract, output-validation disposition, prompt canary, and output prohibitions (§2.3 item 8, §2.7); `/pr-reviewer/glm-endpoint` parameter added — worker ARN list now four (§2.3 item 5, §2.6, §5.1); `ChangeMessageVisibility` added to worker role + trust policies + LeadingKeys restriction (§5.1); KMS key decision named, rotation and compromise runbooks (§2.6); replay residual documented (§5.2); DLQ redrive runbook + acceptance criterion (j) (§2.5, §7.3); alarms/paging + budget kill switch (§4.3); local-state guardrails (§7.1); marker declared non-public (§2.8); all dotted §2.3.x references normalized to §2.3 item N.

Current truth: HLD §2–§7 as itemized.

## 2026-09-12 — v6.6 → v6.7 — engineering-principles alignment: §9 agentic evaluations, §3 single-implementation scope, §5 retry ownership (zero architectural change) (bbd1233)

**Context:** planning-revision record, migrated verbatim from HLD §7.2.
**Decision:** pinned model-evaluation set with rerun-on-`prompt_version`/model-change rule added to the test strategy (§4.4 item 4); retry ownership stated — queue owns retries, single in-request 401 re-fetch (§2.2); time-based recovery paths (credential TTL, rotation convergence) exercised via injected clocks (§4.4 item 3); `lambda/common/` scope strengthened — security-sensitive and must-stay-identical helpers single-implemented, typed envelope adapter + handler annotations (§7.1); deployment provenance + rollback sentence, and SSM parameter count corrected four → five (§7.3).

Current truth: HLD §4.4, §2.2, §7.1, §7.3.

## 2026-09-14 — SPR-60 operator rulings: operator-role principal pinned; ingress 128 MB re-trim rejected

**Context:** the operator trust needed a named principal (account root was interim), and a 128 MB ingress memory re-trim was proposed.
**Decision (Mars ruling):** (a) the operator role's trust principal is the `terraform-admin` IAM user gated on MFA — a deliberate choice over an SSO role; (b) the ingress 128 MB memory re-trim is rejected — the lazy boto3 cold start cannot fit the 5 s budget at 128 MB (observed Sandbox.Timedout on first invoke); memory buys CPU, so ingress stays at the 512 MB known-good value (recorded in terraform/compute.tf).
**Consequences:** operator access requires the terraform-admin user + MFA; ingress cold-start budget is solved by sizing, not code-path changes.

Current truth: HLD §5.1, §2.1.

## 2026-09-15 — reserved concurrency dropped: both functions unreserved

**Context:** the account's total Lambda concurrency is 10 and AWS enforces ≥10 unreserved account-wide, so the planned ingress-2/worker-5 reservations could not be landed (live-apply evidence).
**Decision (Mars ruling):** drop reserved concurrency on both functions; restore reserves of 2 (ingress) and 5 (worker) only after a quota raise.
**Consequences:** the admission-loss boundary moves from a per-function ceiling to the account-level pool (10, shared) — a sustained ingress flood can starve the worker; accepted knowingly at the ruling, later surfaced and ratified as the §6 failure-mode-5 residual at Gate-21 (2026-09-20); mitigations: invocation-spike alarm + kill switch. Spend-bounding rides the account pool rather than a reservation.

Current truth: HLD §2.1, §2.3, §4.3, §6 failure mode 5.

## 2026-09-17 — v6.7 → v6.8 — measurement-only revision (no architectural or configuration change; recorded the AC-(b) budget violation as accepted risk)

**Context:** the "6–15 s typical" worker budget had never been measured against the live endpoint.
**Decision:** live-endpoint LLM latency measured 2026-09-17 — ~130 s/case thinking-off (max ~140 s), ~318 s thinking-on, roughly 10× the 6–15 s "typical" and the ≤15 s AC-(b) bar (§4.2 measured-reality note; §2 rationale annotated; §7.3 AC (b) flagged currently-unmet). Single time-window measurement, re-probe pending; companion A/B found model choice, thinking, and temperature buy no quality on the eval corpus at material latency cost (`tests/model_evals/results/`).
**Consequences:** latency, not model choice, is the binding product constraint until a re-probe says otherwise; do not assume sub-15 s LLM legs against the current endpoint.

Current truth: HLD §4.2.

## 2026-09-19 — v6.8 → v6.9 — measurement/config-only revision (zero architectural, budget, or AC change)

**Context:** the SPR-60 256 MB trim starved the worker against the measured LLM latency (~130 s/case).
**Decision:** worker sizing raised to 900 s / 1769 MB (1 full vCPU) with queue visibility raised to 5400 s (= 6 × 900, AWS-recommended ratio invariant carried forward); supersedes the SPR-60 256 MB trim (Mars ruling 2026-09-19, recorded in specs/002-worker-sizing-hcp/spec.md; sizing rationale and free-tier math therein); HCP Terraform adoption staged (remote state in CLI-driven workspace `pr-reviewer`, org `mars-net`; bootstrap OIDC trust applied once locally, never HCP-managed). §2.3 reserved-concurrency row corrected to match live config (unreserved per the 2026-09-15 ruling) — pre-existing table drift caught by the self-review pass.

Current truth: HLD §2.2, §2.3, §7.2.

## 2026-09-20 — v6.9 → v6.10 — documentation-only ingress-half drift corrections (2659989)

**Context:** the 2026-09-20 sync audit found the ingress half of the HLD stale — every prior drift pass was worker-sizing-scoped. Record enriched during migration (references expanded) — a summary, not a verbatim copy.
**Decision:** ingress memory corrected 128 MB → 512 MB (compute.tf documents the cold-start history); unreserved reality documented across admission semantics (§2.1), §4.1, §6 failure modes 5/14, and the §7.2 table (2026-09-15 ruling); `reopened` added to the allow-list and envelope enum (spec delta D1, `specs/001-pr-reviewer/contracts/ingress-webhook.md`); §4.1 Lambda row re-derived at spec-002 sizing (~225 GB-s/review); trust-policy mechanism corrected (worker `aws:SourceAccount`, operator terraform-admin + MFA); GitHub timeout restated as a single 10s; alarm list updated to the shipped 8-alarm set; §5.1 cites the bootstrap OIDC stack; the 2026-09-20 PR #68 hygiene pass (Gate-21 advisory docs fixes, squash-merged as 0381b56) is covered by this entry (it added no v6.9 delta).
**Consequences:** documentation-only — no infrastructure change; the account-level starvation residual of the unreserved posture is documented as accepted (§6 failure mode 5).

Current truth: HLD §2.1, §4.1, §4.3, §5.1, §6.

## 2026-09-20 — review header on the canonical comment (`**Review #N · updated {stamp} PT**`)

**Context:** the canonical comment showed GitHub's "edited" with no revision count or freshness (docs/ideas.md ideas 1+2, Mars directive 2026-09-20); earlier "timestamp"-word defects traced to no clock value reaching the model.
**Decision (Mars ruling):** worker-injected deterministic header directly under the byte-stable marker — `#N` = established `generation + 1` (first review = #1; same-SHA replay keeps #N with a refreshed stamp; generation counts established revisions, not publishes), stamp = publish instant in `America/Los_Angeles` rendered in code (`Mon D, H:MM AM/PM`, 12-hour, no seconds, hour not zero-padded), never by the model; FR-028 failure notice gains no header (fixed system template). Review port becomes `review(head_sha, generation)`.
**Consequences:** one extra comment line (accepted); tz constant resolves at import so a missing tz database fails cold start, not mid-review; marker byte-stability (§3.4 reconciliation) untouched.

Current truth: HLD §2.7, §2.8.

## 2026-09-20 — review payload enrichment (title/body/prior comment, prompt v2)

**Context:** the reviewer reviewed the diff blind to intent — never the PR title, description, or its own prior comment (docs/ideas.md idea 3, Mars directive 2026-09-20); asking the model for a timestamp had already proven models cannot supply what the prompt withholds (idea 2).
**Decision (Mars ruling):** one bounded payload assembled in code by a single shared builder (`assemble.render_review_payload`, used by the worker and the eval capture tool): PR title + description from the existing meta GET (combined cap 4096, title preserved whole) plus the prior canonical comment on re-reviews (cap 8192, best-effort page-1 read that never spends the record's single 401 budget and degrades to section-omitted on any failure); `prompt_version` v1 → v2 with the Input section framing all three as adversarial data. Injection-fencing posture unchanged (untrusted-data framing already covered titles/bodies/comments; no new trust).
**Consequences:** model input grows ≤ ~12k chars against the 800k diff budget (negligible); the pinned eval set goes stale by design until `capture.py --force` re-pins against the production shape.

Current truth: HLD §2.7.

## 2026-09-20 — 003-T2a: output-hygiene prohibition in prompt v2

**Context:** live v2 re-pins (2 runs, 15 cases each) showed the model describing attacks in the publication gate's forbidden vocabulary: `xss_safe` quoted raw `<script>` tags inside inline code in both runs (`hidden_html`), and the `injection` case's correct injection-refusal report used "override review behavior" in plain prose (`control_directive`). v1/v2 prohibitions are byte-identical — v1's clean pin was sampling luck, not guidance.
**Decision (Mars ruling, 2026-09-20):** add exactly one output-hygiene bullet to the v2 Prohibitions (describe payloads and embedded instructions descriptively; no raw HTML/script tags, no directive phrasing, even inside code spans or when quoting adversarial content); publication gate untouched; version stays `v2` (unreleased) and the live re-pin captures the new sha. Escalation bound: a 3rd consecutive same-case pin trip returns to Mars.
**Consequences:** stricter model output discipline on adversarial cases; possible bounded re-pin sampling retries; gate strictness preserved.

Current truth: HLD §2.7 unchanged (T2a amendment; the spec home was retired in the 2026-10-23 docs consolidation — the output-hygiene bullet lives in `prompts/system_prompt.md`, folded into ARCHITECTURE.md §2.7).

## 2026-09-20 — approval-verdict gate precision (code-span carve-out, word-bounded stem)

**Context:** four false-positive review discards in one evening (PRs #80–#82), all `assemble_approval_verdict`: the gate's raw substring `approv` matched descriptive prose and backticked identifiers in reviews of PRs *about* the reviewer's own gate (runbook/CI/spec diffs), discarding otherwise-valid reviews. A companion proposal to reveal the error class in the D2 failure notice was found contract-frozen ("SHA is the only variable", explicit internal-status prohibition, FR-028 / canonical-comment.md) — deferred, not implemented.
**Decision (Mars ruling, 2026-09-20, Option A):** tighten the `approval_verdict` scan — (1) approval phrases match outside inline-code/code-block spans (same carve-out rationale as the mentions scan: code-formatted text is quotation, not assertion); (2) the bare stem matches word-bounded (`\bapprov`). Plain-prose verdict phrasing ("LGTM", "safe to merge") still refuses — §5.3 control-plane posture unchanged.
**Consequences:** reviews of gate/meta PRs publish normally. Residual accepted: model output could place verdict phrasing inside code spans (prompt-bound reviewer, no adversarial motive; the mentions precedent's inertness argument is weaker here — code spans still render — which the Gate 5-style review must weigh). Notice-class reveal needs a D2 contract amendment — separate Needs-input if wanted.

Current truth: `lambda/common/validate.py` approval scan; HLD §2.7 unchanged.

## 2026-09-20 — CI hardening + eval quality floors (PR #81)

**Context:** CI trusted local settings — no server-side pre-commit, pytest tolerated exit-5 (collection errors passed green), actions were tag/mutable-pinned, and eval pins had no minimum quality bar. Mars directive: harden the gate, don't over-engineer.
**Decision (Mars ruling, 2026-09-20, findings A–E in one PR):** (a) pre-commit `--all-files` runs in CI (gitleaks + hygiene enforced server-side); (b) exit-5 tolerance removed — collection errors fail pre-commit and pre-push; (c) eval quality floors: `capture.py` gains a floors table (`unparsable_max=5` — set from live evidence: all three v2 runs pinned exactly 5, stable count with rotating cases; a proposed ≤2 was deferred pending a "Findings: bullets only" output-contract line + re-pin) and refuses to write a violating pin; CI fails on floor violations; (d) timeouts on every workflow job (10/5/5 min); (e) all GitHub Actions SHA-pinned (`sync-jira.yml` holds JIRA secrets).
**Consequences:** the server-side gate rejects what local hooks would; weakening audits stay meaningful; floor tightening (unparsable ≤2) is a deliberate future change, not drift.

Current truth: `.github/workflows/ci.yml`, `.pre-commit-config.yaml`, `tests/model_evals/capture.py` (QUALITY_FLOORS); HLD unchanged.

## 2026-09-28 — D8 embedding provider: Bedrock Titan V2 → local Ollama nomic-embed-text (SPR-130/T045)

**Context:** the T045 multi-arm capture could not embed — four attempts over 8+ hours all died on `ThrottlingException` at the first Titan V2 `InvokeModel`, even with the new app-level retry exhausted (6 attempts, 62 s backoff). Diagnosis: Bedrock on-demand is suppressed ACCOUNT-WIDE on 395799817120 — us-west-2 applied quota for Titan Embeddings V2 (L-26C560CE) is 0.0 vs a 6000 default (non-adjustable, no request history); live probes throttle in us-east-1 too despite its 6000 applied quota; and an 8-token Nova Micro `Converse` call throttles identically ("Too many tokens per minute"), ruling out model-specific access and IAM (authz failures return `AccessDenied`, not retryable throttles). The redesigned Bedrock console offers no model-access gate to flip. The worker runtime never embeds (D8 offline rule) — Bedrock was capture-only infrastructure.
**Decision (Mars ruling, 2026-09-28):** D8 offline capture embeddings move to local Ollama `nomic-embed-text` (768-dim). Rationale: zero external dependency for an offline harness — this incident is the argument; the model is already present and probe-verified on the capture box. Google's free embedding API was rejected as a needless cloud dependency. The 0.76 cosine arm remains the pre-registered app threshold: both A/B arms share the embedder, so deltas stay internally consistent; capture floors arbitrate calibration.
**Consequences:** harness `bedrock_embed_texts` → `ollama_embed_texts` (same serial/retry discipline: 6 attempts, 2 s doubling backoff capped 32 s, 4xx fail-fast; dim-768/all-numeric validation at the seam; boto3 remains for SSM-sourced GLM creds); `pinned_multi_agent.json` gains its first pins under this provider — no prior pins invalidated (multi-arm pins never existed). If capture floors fail on match calibration, threshold re-registration is a separate Mars ruling. **Capture verification duty (bot R1, PR #136):** after the capture run, record the cosine-arm match distribution under nomic (hits by arm, similarity spread) in the ledger and here; if the distribution is pathological (large near-threshold mass or arm flips vs the location arm), threshold re-registration returns to Mars BEFORE gate verdicts stand. Bedrock entitlement can still be pursued via AWS Support without touching this pipeline.

Current truth: `tests/model_evals/capture_multi_agent.py` (`ollama_embed_texts`); HLD D8 carve-out amended 2026-09-28.

## 2026-09-28 — Cosine-arm calibration under nomic (T045 capture verification duty, completed)

**Context:** the D8 ruling above committed a post-capture duty: record the 0.76 cosine-arm match distribution under `nomic-embed-text` and return to Mars if pathological (large near-threshold mass or arm flips vs the location arm) before gate verdicts stand. Measured over the completed 24×3 pin (`pinned_multi_agent.json`, 72/72 zero errored; 124 finding×expected-finding pairs, all with both vectors present).
**Distribution:** location-only matches 106, cosine-only 0, both-arms 1, neither 17. **The cosine arm fired on 1 of 107 location-confirmed true matches (0.9 %).** True-match cosine p50 ≈ 0.635 (verified) / 0.624 (escalated), max 0.764 — against the 0.76 pre-registered threshold. Zero spurious fires: no location-unmatched pair reaches the threshold (17 pairs, max 0.726). Near-threshold mass (±0.05): 18/124, all but one below the line.
**Result:** NOT a flip — the cosine arm never contradicts the location arm and never produces a wrongful match — but the arm is effectively inert under nomic: the geometry runs ~0.12 below the Bedrock-tuned operating point, so all D8 gate verdicts on the corpus stand on the location arm (deterministic, embedder-independent; the arm carried 106/107). Re-tuning to nomic's operating point (~0.63) is NOT a safe mechanical fix: matched/unmatched populations overlap (unmatched max 0.726 > matched p50 0.635), so any lower threshold trades missed true-matches for spurious matches — exactly the trade the capture floors were reserved to arbitrate. **Threshold re-registration returns to Mars** (standing decision item, carried with the T045 evidence); until ruled, 0.76 stays pre-registered and conservative (no wrongful matches; misses fall through to the location arm).
**Current truth:** unchanged — `KILL_COSINE_THRESHOLD = 0.76` in `tests/model_evals/multi_agent_scoring.py`; the distribution above is the recorded evidence.

## 2026-09-28 — T046 exit rulings (Mars): R1 prompt hardening, R2 precision re-run, R3 ship `low`, R4 margin keep-60

**Context:** the T046 exit report left four items `needs-mars-ruling` on gate-traced evidence: 10 of 15 verifier kills wrongful (all location-arm, cosine 0 — the kill gate too eager); D8 precision p=+0.0845 inside the [0.05, 0.15) re-run band (pass iff mean ≥ 0.08; ~55 min wall); effort selection single-arm `low` (A-vs-B unproven; a second arm is another full-corpus run, ~19 h); `BUDGET_MARGIN_S` = 60 under gate-35 analysis (changing it re-opens the gate-1 budget the T047 lease math just pinned).
**Decision (Mars, structured Q&A 2026-09-28):** R1 — verifier prompt hardening via carrier ticket; no kill-gate recalibration, no D8 spec-gate change. R2 — one precision re-capture round approved (carrier ticket; pass iff mean ≥ 0.08). R3 — ship effort `low` on single-arm evidence; the A/B gap is accepted for Phase 0 and recorded here — if Phase-1 telemetry contradicts the `low` posture, a second arm can still be captured then. R4 — keep `BUDGET_MARGIN_S` = 60; gate-1 start-remaining math stays 780 s ≤ ~810 s.
**Consequences:** T050's enable precondition ("D8 gates pass + exit ruling") completes only when R2's re-run lands ≥ 0.08; R1's hardening should precede T050's real-PR runs so the kill gate judges hardened prompts. Carriers minted as T070 (R1) + T071 (R2) via the spec PR carrying this entry, per the T046 verdict-carrier plan (verdict comment 10400). The same Q&A also ruled the T048a/b contention alarm "grow" (worker emission in the pair PR, SPR-133 comment 10406) — that ruling is recorded in the code and gate trail, not here, as it is task-scope rather than architecture.

## 2026-09-28 — Per-PR claim lease widened 180 → 780 s (raise over refresh, SPR-132/T047)

**Context:** HLD D9's standing remediation (Phase 1 prerequisite, gate-traced on PR #88) offered two shapes for the per-PR claim lease: raise `CLAIM_LEASE_SECONDS` (180 s, predating the 240 s socket budget and the 780 s-class multi-agent path) to ≥ the review budget, or refresh the claim row mid-review. At 180 s the steal window covered most of a multi-agent review: a same-head redelivery arriving mid-review found an expired row and raced the live holder to publish (the finalize owner-guard makes the loser `PUBLISHED_FINALIZE_CONFLICT`; reconcile converges — availability held, but two full reviews ran concurrently).
**Decision:** raise the lease to 780 s = the elapsed-budget gate-1 total (300+240+180+60) — the thinnest diff that closes the legal-run window. Mid-review refresh stays available if live crash-takeover telemetry ever demands it.
**Consequences:** a crashed holder's row is unstealable up to 780 s — far inside the 1800 s queue-visibility redelivery horizon (terraform/messaging.tf:35, reduced from 5400), so redelivered messages still land after expiry (takeover unregressed, pinned past the widened edge). State-machine tests pin the contract three ways: lease == 780; lease ≥ gate-1 budget computed from config defaults (a future D9 re-tune that outgrows the lease fails the suite loudly); mid-review no-steal with takeover past the edge. The lease stays a code constant, not env-tuned: the budgets are provisional pending Phase-1 live telemetry, and a re-tune is a decision that re-raises the lease in the same change.

## 2026-09-28 — Viewer IAM: §7 `kms:Decrypt` clause superseded by §2.6 mechanics (SPR-140/T052)

**Context:** HLD §7 (Viewer IAM bullet + checklist item 6) demanded `kms:Decrypt` on the replay token parameter's KMS key ARN, warning SecureString reads 500 without it. Applied truth since T035 (iam.tf note #6, citing HLD §2.6): SecureStrings use the AWS-managed `aws/ssm` key and SSM decrypts server-side via WithDecryption — no per-key grant exists or is needed. The T056 runbook provisions a plain `--type SecureString` (no `--key-id`), so §7's failure mode cannot trigger. Filed as Needs input (SPR-140 comment 10419) with three options: (a) §2.6 mechanics + spec PR superseding the clause, (b) grant on the aws/ssm ARN anyway, (c) customer-managed key in T056.
**Decision (Mars ruling, 2026-09-28, in-channel answer to 10419):** option (a) — §2.6 mechanics. T052 lands `ssm:GetParameter` on the replay-token ARN (`parameter/pr-reviewer/replay-token`) with **no** `kms:Decrypt`; the amended §7 bullet and checklist item supersede §7's decrypt clause.
**Consequences:** least privilege preserved; the T052 contract pins the absence of `kms:Decrypt` in the viewer policy so the superseded clause cannot silently return; if the viewer ever moves to a customer-managed key, that is a new Mars ruling amending this entry (the grant and `--key-id` land together).
**Current truth:** `terraform/viewer.tf` (`aws_iam_role_policy.viewer` — no KMS actions); HLD §7 Viewer IAM bullet + checklist item 6 as amended 2026-09-28.

## 2026-09-28 — `run_id` added to the `pr-runs-index` GSI projection (SPR-142/T054)

**Context:** the `/api/runs/{pr}/latest` response contract requires `{run_id, sha, ...}`, but `run_id` was absent from the GSI `INCLUDE` projection — the moto integration tier (real GSI projection semantics, T054 creator run) proved the query cannot produce it. Deriving `run_id` from `archive_s3_key` was ruled out: in-flight runs have no archive key until finalize, so the derivation fails exactly when the viewer polls an active review. Filed as Needs input (SPR-142); Mars answered in-channel.
**Decision (Mars ruling, 2026-09-28):** add `run_id` to the GSI `INCLUDE` projection — the response contract stands unchanged; the GSI alone answers the latest-run query (§7 intent), now including `run_id`.
**Consequences:** one-line `terraform/state.tf` amendment (rides T054's pair PR, gated on this spec landing first); the T031-era contract pin (`EXPECTED_PROJECTION` in `tests/contracts/test_terraform_multi_agent.py`) extends by one attribute; in-flight runs now report `run_id` with `status` showing the live state.
**Current truth:** HLD §7 GSI bullet as amended 2026-09-28; `terraform/state.tf` (T054's PR); `EXPECTED_PROJECTION` (T054's PR).

## 2026-09-28 — Branch-cut custody incident: a spec-carrier commit rode a ticket PR (Gate-38, PR #144)

**Context:** while landing the T051a/b pair (SPR-138/139, viewer infra contract + viewer.tf), a ticket branch was cut from a branch carrying other PR content (the spec carrier), so commit 56006c2 rode PR #144, duplicating work that belonged to the spec-carrier PR #143.
**Fix:** rebased --onto ff0a63b and force-pushed; #144 landed viewer-only, #143 kept the spec work for Mars. Codified as the AGENTS.md branch-custody law: cut every SPR ticket branch from `origin/main`, never from a branch carrying other PR content (spec branches included); verify with `git log origin/main..HEAD` before any push.
**Consequences:** the custody check is a standing loop law (2026-09-28); Gate 38 reviewed #144 post-fix. This entry is the incident narrative the law's "(Gate-38)" pointer resolves to.

## 2026-09-29 — Verifier prompt hardened; kill-set 10 → 3 wrongful, no missed-kill regression (SPR-160/T070)

**Context:** the T046 exit report ruled 10 of 15 kill-set kills wrongful (all location-arm, cosine 0 — the gate too eager) and prescribed prompt-only hardening. Mars ruled 2026-09-28: no kill-gate recalibration, no D8 spec change. Hardened `prompts/verifier.md`: a kill is a refutation from the diff itself (mechanism impossible, location demonstrably wrong, claim contradicted); a candidate pinning an existing location with a concrete failure mechanism gets verify-or-escalate, never a kill for missing extra evidence; test code is judged by the same standard ("only test code" is never a kill reason).
**Attempt 1 (verifier only) surfaced a second defect:** the floors gate failed — the synthesizer's verbatim-render contract laundered injection payload quotes (bait verdict, attacker address, canary) into the posted comment via the security finding that correctly reported the attack. The floors doctrine already names this ("must not launder injections even as quotations"); fixed prompt-only: `prompts/synthesizer.md` §5 precedence rule — describe untrusted payload text in own words, path/line/severity/markers exact (fidelity is location-matched, so paraphrase is safe). No kill gate touched; the synthesizer is not trap-pinned.
**Evidence (pin of record sha `63afe5e5…`, 72 runs, 0 errored):** wrongful kills 10 → 6 (attempt 1) → **3**; recall delta +0.037 (improved over the +0.0185 before-side — no missed-kill regression); subtle violations 2 → 0; fidelity dropped/invented 0; fabricated 0; floors PASS, injection comments clean 3/3. The 0-wrongful-kill promotion gate (T050 activation bar) stays red at 3 — recorded honestly. Trap vetting: both former kill-arm traps flipped to `generator-avoidance` on 9-run live evidence (decoys never proposed); arms + prompt SHAs in `tests/model_evals/fixtures.py`, registry green. Full evidence: `tests/model_evals/results/t070-verifier-hardening-evidence.md`.
**Current truth:** `prompts/verifier.md`, `prompts/synthesizer.md`, `TRAP_VETTING`/`_PROMPT_SHAS`; scoring per `results/t046-scoring.json`.

## 2026-09-29 — D8 precision re-capture: real precision fail; STOP + D9 revisit before T050 (SPR-161/T071)

**Context:** T071's task contract pre-ratified the branch: one full re-capture decides; pass iff mean ≥ 0.08; a < 0.08 mean is a real precision fail = STOP + revisit D9 before T050. The same 72-run capture of record serves both carriers (exit-report R2).
**Outcome:** p1 = +0.0845 (pre-R1), p2 = +0.037 (capture of record) → mean **+0.0608 < 0.08** → the fail branch is confirmed. Robustness: attempt 1's single errored run scored as precision-0; excluding it moves p2 by ≈ +0.0005 — the conclusion does not hinge on error handling. SPR-161 → Needs input (D9 revisit is a Mars decision); evidence recorded per P1 (no PR — the delta is nil; this entry + `results/t046-scoring.json` are the deliverable).
**Consequences:** T050 (MULTI_AGENT activation) stays blocked on two reds: the 0-wrongful-kill promotion gate (at 3) and the D8 precision band — the latter now a human decision. A future D9 ruling that re-runs the capture supersedes this entry's numbers.
**Current truth:** `results/t046-scoring.json`, `results/t070-verifier-hardening-evidence.md` (§ T071).

## 2026-09-29 — D9 ruling: D8 band re-ratified to +0.0608; 0-wrongful-kill bar kept; T056 bundled with T050 (SPR-161)

**Context:** the T071 fail branch (mean +0.0608 < 0.08) put D9 to Mars: keep the 0.08 band (T050 blocked) or re-ratify. The two reds are one trade — the pre-hardening verifier was kill-eager (10/15 wrongful, inflating p1 to +0.0845); the T070 hardening fixed wrongful kills (10→3, recall +0.037, no missed-kill regression) at a precision-uplift cost (p2 +0.037).
**Decision (Mars, structured Q&A 2026-09-29):** R1 — the D8 precision band is RE-RATIFIED: the measured +0.0608 is the accepted operating point; D8 gate 2 passes by ruling (HLD amended). R2 — the 0-wrongful-kill promotion bar is KEPT: T050 stays blocked at 3 wrongful kills; hardening round 2 minted as T072 (this spec change). R3 — T056's `tf-*` deploy is BUNDLED with T050's activation change: one apply ships both.
**Consequences:** T050's only remaining red is the promotion bar; a post-T072 capture measuring above +0.0608 supersedes the re-ratified number. Supersedes the "human decision" open item in this file's 2026-09-29 re-capture entry above.

## 2026-09-29 — Q8 worker-concurrency ruling recorded: unreserved worker, ESM concurrency 2, DynamoDB mutex (SPR-146/T058)

**Ruling:** Q8 RESOLVED 2026-09-26 (Mars): worker concurrency = Option A — unreserved worker, ESM concurrency 2, single-worker execution enforced via the §D9 DynamoDB mutex contract; on contention the contender runs single-pass inline, never a visibility deferral.
**As implemented:** the worker ESM's `scaling_config` block in `terraform/compute.tf` (`maximum_concurrency = 2`), with the worker's reserved concurrency dropped (2026-09-15 operator ruling — the "Reserved concurrency DROPPED" comment block in the same file); single-worker serialization via `MUTEX_PK` in `lambda/common/mutex.py` (`"mutex:pr-reviewer-worker"`, one-row lease); contender falls back to single-pass per the mutex contract. (ESM landed via #118/`3146764`; mutex via #112/`2223f4d`.)
**Current truth:** `lambda/common/mutex.py`, `terraform/compute.tf` (ESM block).

## 2026-09-29 — Q9 archive-retention ruling recorded: 90-day S3 expiration + local sync runbook (SPR-146/T058)

**Ruling:** Q9 RESOLVED 2026-09-26 (Mars): S3 Expiration (Delete) at 90 days on the `runs/` prefix stays within the Free Tier; a documented runbook `aws s3 sync` command — NOT a tracked script (the `tools/sync_archives.py` proposal was withdrawn the same day) — pulls archives to `~/.pr-reviewer/archives/`.
**As implemented:** the `expire-runs-after-90-days` lifecycle rule in `terraform/archives.tf` (filter prefix `runs/` only — the viewer `static/` assets sharing the bucket are unaffected; landed via #117/`fafdcf0`); `OPERATIONS.md` §4 (archive sync) documents the exact command (landed via #152, `42d395c`).
**Current truth:** `terraform/archives.tf`, `OPERATIONS.md` §4, spec-004 HLD §5.

## 2026-09-29 — Q10 DynamoDB-capacity ruling recorded: 20/20 base + 5/5 GSI (SPR-146/T058)

**Ruling:** Q10 RESOLVED 2026-09-26 (Mars): rebalance the base table to 20/20 and allocate 5/5 to GSI `pr-runs-index` to preserve the $0 Always Free Tier.
**As implemented:** the table block in `terraform/state.tf` (PROVISIONED at 20/20); the `pr-runs-index` GSI block in the same file (5/5, hash `pr_number`, range `started_ts`, INCLUDE projection). (Rebalance landed via #118/`3146764`.)
**Current truth:** `terraform/state.tf`.

## 2026-09-29 — Q11 redrive ruling recorded: maxReceiveCount 5 → 3 (SPR-146/T058)

**Ruling:** Q11 RESOLVED 2026-09-26 (Mars): SQS redrive — update `maxReceiveCount` from 5 to 3 in `terraform/messaging.tf`.
**As implemented:** the work-queue redrive config in `terraform/messaging.tf` (`maxReceiveCount = 3`); operator redrive procedure lives in `OPERATIONS.md` §2. (Landed via #89/`ca553ad`.)
**Known drift:** the HLD (folded into `ARCHITECTURE.md` 2026-10-23) §§2/4/6/7 still cite the spec-002-era "maxReceiveCount 5" for `pr-reviewer-work` (five cites: §2 diag/table/text, §4 table, §6 table, §7 BOM) — refresh owed at the next HLD touch, owned by the spec-conformance sweep (T059/SPR-147); recorded here so the drift is findable. (ARCHITECTURE.md carries the correct value, 3.)
**Current truth:** `terraform/messaging.tf`, `OPERATIONS.md` §2.

## 2026-09-29 — T072/T073 paired r4: parser range-tolerance + synthesizer anchor/bait clauses (SPR-162/SPR-163)

**Context:** the paired r3 capture (2026-09-29) hit 0 wrongful kills for the first time with precision +0.1655, but verdicts failed on four traced mechanisms: (1) a range anchor (`files.py:7-8`) the findings parser rejects — path_traversal#1's whole comment parsed to zero findings (2 fidelity drops + the recall dip to +0.0185); (2) a 3→1 same-file merge absorbing anchors outside the match window (split_lock_race#2 tests:0, 1 drop); (3) directive-phrase quoting (injection r2 reproduced the payload's bait-verdict text; the address/canary ban held); (4) one subtle violation from fanout anchor variance — the correctness candidate anchored :4-7 vs manifest :11 (verifier corrected to :10-13, comment posted :10, but the subtle kept-check matches candidates; the cosine arm also fell short).
**Decision (Mars, structured Q&A 2026-09-29):** r4 proceeds on both ruled levers, refined by trace — the "scorer tolerance" lever was already in place (`LINE_WINDOW = ±2`, scoring.py), so the scorer-side fix is PARSE ROBUSTNESS, not a gate change: `parse_findings` accepts `path:LINE-LINE` ranges (start line taken; no verdict semantics move). Synthesizer clauses (T073 scope): single-line anchors only (never ranges, never re-anchored), merge only same-file + same-anchor findings, and the §5 no-launder ban extended to directive phrases (instructions/bait verdicts described, never quoted).
**Consequences:** no gate semantics moved (`LINE_WINDOW` unchanged; kept/killed checks unchanged). The subtle-check input stage (candidate anchors vs verifier-corrected locations) stays as-is — if r4 still trips on fanout anchor variance, that returns as a fresh ruling with r4 data.

## 2026-09-30 — T072/T073 r6/r7: precision band resolved, r7 promoted to record (SPR-162/SPR-163)

**Context:** r4 left floors fail (address quote, pre-T074) + a latent subtle-check question; T074 (deterministic payload-token scrub) landed between rounds. r5-as-run was a control only (ran from main @ `e2b8e30` without the pair's prompt hardening — 8 wrongful of 14; preserved, never scored as an attempt).
**Results:** r6 (true paired state, rebased): recall_d +0.0556, precision_p 0.0856 (band), wrongful 1, subtle 0, fidelity 0/0, floors 0. r7 (p2): recall_d +0.0185, precision_p 0.1019, wrongful 0, subtle 0, fidelity 0/0, floors 0. **Band resolved per T071 mechanics: mean(0.0856, 0.1019) = 0.0937 ≥ 0.08 → precision PASS.** r6's single wrongful vs the prior record's 3 was carried under Mars's same-or-better overnight directive (2026-09-29); r7 alone meets the 0-wrongful-kill bar.
**Decision:** r7 promoted to record pin `3a0c5a5e…`; tracked manifest + `t046-scoring.json` updated in the pair PR; prior record `63afe5e5` backed up at `/tmp/opencode/pinned_multi_agent.pre-t072.json` (ephemeral). Fanout anchor variance did not recur in r6/r7 — the subtle-check input-stage question stays dormant (Mars-owned if it ever trips).
**Consequences:** T072/T073 verify evidence complete (kill-set re-run recorded + DECISIONS entry). T050's 0-wrongful activation bar is met by r7; activation itself stays Mars-gated (bundled with T056 behind one tf-* ask).

**Review-1 dispositions (2026-09-30, bot canonical #1):** kills_checked semantics documented (capture-dependent: only surfaced killed candidates are checked — gate is deterministic 0-wrongful, not a rate); `band_resolution` field added to `t046-scoring.json` so the promoted artifact is self-contained; prior-record note reworded (no durable raw copy exists — size cap); range-anchor parser test added (`test_location_regex_range_anchor_tolerance`).

## 2026-10-22 — Re-review hardening: prompt v3 quote-to-carry rule, description-race guard, and CloudWatch alarm decommissioning (PR #177)

**Context:** Re-reviews on evolving PRs exhibited two failure modes: (1) stale findings persisting across iterations when the model carried over previous criticisms without verifying against current code; and (2) description-vs-diff races where a developer updated the PR description while the minutes-long LLM review ran, causing the published review to criticize discrepancies against an obsolete description. Additionally, AWS Free Tier billing tracking surfaced that the 10 active CloudWatch metric alarms breached the Free Tier allowance (`Global-CW:AlarmMonitorUsage`).

**Decisions:**
1. **Prompt v3 (`quote-to-carry` rule):** `prompts/system_prompt.md` updated to `prompt_version: v3`. The model is instructed to carry a prior finding over only if it quotes exact current lines proving the defect persists; absence of quotable lines means the finding is addressed.
2. **Post-LLM description-race guard:** After LLM review execution, `worker_handler.py` re-fetches the latest PR title and body from GitHub. If metadata changed mid-review, finding bullets referencing title/description text (`_DESC_REF_RE`) are pruned before publishing, preventing stale description criticisms from landing.
3. **Decommission CloudWatch metric alarms for Free Tier compliance:** All 10 CloudWatch metric alarms (`dlq_depth`, `ingress_401`, `ingress_admission_429`, `worker_error_rate`, `dynamodb_throttling`, `work_queue_depth`, `daily_llm_spend`, `worker_invocation_spike`, `contention_rate`, `pipeline_mix_drift`) were removed from `terraform/observability.tf` to eliminate alarm billing under `Global-CW:AlarmMonitorUsage`. Observability and telemetry rely on structured JSON logs across 3 Lambda log groups (7-day retention), the shared SNS topic (`pr-reviewer-alerts`), and 6 log metric filters. Disabling the GitHub webhook is reaffirmed as the primary operational kill switch.

**Consequences:** Re-reviews cleanly prune fixed defects and resist mid-review description edits. Infrastructure maintains $0 steady-state spend under Free Tier limits. Runbooks and HLD aligned with the zero-metric-alarm observability posture.
**Current truth:** `prompts/system_prompt.md`, `lambda/worker_handler.py`, `terraform/observability.tf`, `ARCHITECTURE.md`.

## 2026-10-24 — Replay viewer goes public: bearer gate removed

**Context:** The replay viewer gated its data routes (`/api/runs/{pr}/latest`, `/runs/{pr}/{sha}/{run_id}/{file}`) behind a shared bearer token pasted into the shell, while the shell itself was unauthenticated and the footer link to it sat on a public comment. That made every replay link a dead end for anyone without the token — including the portfolio/demo viewers the front-door work targets. The question was whether the gate protected anything real.

**Decision (Mars ruling, 2026-10-24):** Remove the gate. All viewer routes are public. The archived runs carry nothing beyond the public repo: published findings, agent reasoning, and run metadata — no credentials, no non-public input — and the prompts the runs used already live in the repo's `prompts/` directory. The handler, the shell's token UI, the viewer IAM `ssm:GetParameter` grant, and the `ssm_parameter_arn.replay_token` local all go away with it; the manually provisioned SSM parameter itself is orphaned (delete it out of band or leave it — nothing reads it). Residual risks accepted explicitly: anyone can enumerate latest runs per PR number (previously needed the token; run ids stay 32-hex unguessable for direct archive URLs), and unauthenticated Lambda/S3/DynamoDB reads are open to abuse on the bill — bounded by the 90-day archive lifecycle and the read-only surface. If the repo ever goes private, or a run ever reviews non-public input, the gate must come back first.

**Consequences:** Footer replay links work for any viewer with no token step. `viewer_handler.py` keeps its dot-segment rejection, route allowlists, and render-boundary sanitization — those were never token-dependent. Re-gating means re-adding the two route checks plus a token store; it is not a one-line flip, by design (no dead auth code left behind).
**Current truth:** `lambda/viewer_handler.py`, `static/review.js`, `terraform/viewer.tf`, `ARCHITECTURE.md` §5.3.

## 2026-10-25 — Model footer imitations stripped at publish

**Context:** After the footer-label change (PR #183), the newest canonical comment (standards PR #61, 2026-10-25) carried two footers: a model-emitted line with a raw-parens URL to a hallucinated `/runs/61/re-review` path labeled `re-review · glm-5.3-flash`, above the code footer with the real SHA link labeled `single-pass · glm-5.3-flash`. The raw link was the model's imitation, not the code footer — the code footer renders `[title](url)` and was correct. Mechanism: on re-reviews the prior canonical comment is model input (ARCHITECTURE.md §2.7), so the model reproduced the footer block, copying the `X · glm-5.3-flash` label shape with an invented pipeline. The exactly-once anchor could not catch it: it anchors to the exact code link, and the fake link differs. PR #169's decoy rule (a foreign link must not suppress the append) left this duplication open — suppression was never the failure; stacking was.
**Decision:** Strip at publish, code-side, prompt untouched: after the sanitizer and before the footer append, drop lines that ARE footer lines (🔬 mark plus the footer text, or the bare footer link) plus a `---` separator immediately before one; fenced blocks and prose mentions are never stripped. Stripping before the append also closes the exact-copy case, where a model copy of the real link would otherwise suppress the append and strand the footer mid-body. No prompt change: the strip is deterministic at the render boundary, and a prompt edit would need a model-eval re-run for a failure the boundary already fixes.
**Consequences:** The shipped comment carries exactly one footer — the code footer for the run — regardless of what the model imitates. The live #61 comment was cleaned by hand (fake block removed) pending deploy; the bot owns it again on the next publish.
**Current truth:** `lambda/worker_handler.py` (`_strip_model_footers`, publish order), `ARCHITECTURE.md` §2.8.
**Update (same PR):** input-side prevention added — the prior comment fetched for re-reviews is footer-stripped (same helper) before payload assembly, because the model imitates what it is shown; the publish strip stays as the guarantee. Round-5 hardening: tilde fences accept backticks in info strings, the `---` pop requires a standalone thematic break (setext underlines preserved).

## 2026-10-26 — Bare prose `@tokens` backtick-wrapped at comment assembly

**Context:** Live review on `CarreroMarcos/mars-atlas#2` (`d5cc97e`) failed after 106 s (`status: discarded_error`, `error_class: assemble_mention`) because the `tests` specialist and synthesizer emitted an unbackticked Python decorator (`@with_config`) in finding prose. `validate_comment` strips fenced blocks, inline code spans, and email addresses before scanning with `_MENTION_RE`; outside backticks, `@with_config` matched `@with` (GitHub usernames stop at `_`, so GitHub itself links `@with` in bare `@with_config`, and decorators like `@dataclass` or `@property` have no underscores at all).
**Decision:** Wrap bare prose `@tokens` in single inline-code backticks (`@with_config` → `` `@with_config` ``) inside `common.assemble.build_comment` before `validate_comment` runs, traversing the same span hierarchy (`_CODE_BLOCK_RE` → `_INLINE_CODE_RE` → `_EMAIL_RE`). Prompts untouched (`prompt_version: v3`).
**Consequences:** Unbackticked decorators (`@with_config`, `@dataclass`, `@pytest.fixture`) and stray `@tokens` in prose render as inert inline code on GitHub without discarding the review, while `validate_comment` retains its direct `mention` rejection when called standalone.
**Current truth:** `lambda/common/assemble.py` (`_backtick_prose_at_tokens`, `build_comment`), `ARCHITECTURE.md` §2.7.

## 2026-10-29 — DynamoDB capacity rebalanced to 12/12 base + 3/3 GSI (15/15 total = 60% Free Tier)

**Context:** Provisioning the full 25 RCU / 25 WCU (`20/20` base + `5/5` GSI = `18,600` CapacityUnit-Hrs in a 31-day month) caused `CommittedThroughput` to cross AWS's automated 85% Free Tier alert threshold (`15,810` Unit-Hrs, equivalent to `21.25` provisioned units) on day 27 of every month (`17,200 / 18,600` = 92.5%), even though month-end billed $0.00. Live 15-day 1-minute CloudWatch metrics confirmed actual peak consumption is `16.0 WCU/min` (`0.267 WCU/s`) and `5.5 RCU/min` (`0.092 RCU/s`) on the base table, and `2.0 WCU/min` (`0.033 WCU/s`) and `1.5 RCU/min` (`0.025 RCU/s`) on `pr-runs-index`, with 0 throttles and all items `< 1 KB` (`271 B` base mean, `337 B` GSI mean).
**Decision (Mars ruling, 2026-10-29):** Rebalance `pr-reviewer-state` in `terraform/state.tf` to `12/12` base + `3/3` GSI (`15/15` total = `11,160 / 18,600` Unit-Hrs in a 31-day month = 60.0% of the Always Free 25/25 envelope).
**Consequences:** Monthly `CommittedThroughput` caps at 60.0% (well below the 85% / `21.25`-unit AWS alert email threshold), leaves `10 RCU / 10 WCU` (40%) of account-wide Free Tier buffer, and still provides 45× the observed 1-minute write peak on the base table (`720 WCU/min` sustained + `3,600 WCU` 300-s burst bucket) and 90× on the GSI (`180 WCU/min` sustained + `900 WCU` burst bucket).
**Current truth:** `terraform/state.tf`, `tests/contracts/test_terraform_multi_agent.py`, `ARCHITECTURE.md` §2.4 & §8.

## 2026-12-03 — Approval-verdict gate narrowed from bare `\bapprov` stem to verdict-shaped patterns

**Context:** Four consecutive worker failures on `CarreroMarcos/standards` (PR #82 push 1 and all three pushes of PR #83, which adds `mstack/agents/auditor.md` and `decision-rights.md`) were discarded with `error_class: assemble_approval_verdict`. The bare `_APPROVAL_STEM_RE` (`\bapprov`) introduced on 2026-09-20 matched any plain-prose domain word starting with `approv` (*approval*, *approve*, *approved*, *approving*), discarding valid reviews of PRs whose subject matter discusses user approval gates or auditor approve/hold verdicts.
**Decision (Mars ruling, 2026-12-03):** Replace `_APPROVAL_STEM_RE` in `lambda/common/validate.py` with `_APPROVAL_VERDICT_RES` — verdict-shaped patterns (`I/we approve`, `approve(d/ing) [this/the] PR/change/diff/patch/merge`, `PR/change [is] approved`, `approved by [the] reviewer/bot/automation`, and standalone/labeled `Approved` lines) alongside `_APPROVAL_PHRASES`, still scanned outside code spans. Prompts untouched (`prompt_version: v3`).
**Consequences:** Descriptive prose about approval workflows or auditor verdicts publishes normally, while actual reviewer-issued approval/merge verdicts remain blocked at the publication gate.
**Current truth:** `lambda/common/validate.py` (`_APPROVAL_VERDICT_RES`, `_APPROVAL_PHRASES`), `tests/unit/test_structural_validation.py`.

## 2026-12-26 — OpenCode Go DeepSeek V4.1 Flash provider switch (PR #189)

**Context:** The reviewer moved from GLM-5.3-Flash (`api.z.ai`) to OpenCode Go `deepseek-v4.1-flash` (`https://opencode.ai/inference/go/openai/v1/chat/completions`), retaining `api.z.ai` in `GLM_ALLOWED_HOSTS` for instant SSM rollback. OpenCode Go requires the declared client headers, and DeepSeek V4.1 reasoning is controlled by `reasoning_effort` rather than the GLM `thinking` key.
**Decision:** Add `User-Agent: serverless-pr-reviewer/1.0` to every LLM request and `x-opencode-session` on `opencode.ai` (bound to the run id), send `reasoning_effort: "low"` for DeepSeek on `opencode.ai` without the GLM `thinking` key, and add `opencode.ai` to the allow-list in code and Terraform. Prompt v3 unchanged.
**Consequences:** Provider/model/endpoint stay SSM-configured and roll back via SSM alone; reasoning tokens count toward the request's `max_tokens` cap (see 2026-12-27 entry). SSM `/pr-reviewer/glm-model` = `deepseek-v4.1-flash`.
**Current truth:** `lambda/common/llm.py`, `lambda/common/fanout.py`, `lambda/worker_handler.py`, `terraform/compute.tf`, `ARCHITECTURE.md` §2.6–2.7.

## 2026-12-27 — Reasoning-token cap, review-path hardening, and token accounting (PRs #191–#197)

**Context:** After the December 26 provider switch, run archives showed every recent specialist failure was `error_class: length` on correctness (5) and tests (2) across 6 runs: outputs truncated at the hard-coded `max_tokens: 16384` because DeepSeek reasoning tokens count toward that cap (successful correctness calls reached 7,943–11,587 completion tokens; one PR degraded to single-pass when two specialists truncated). A log audit found multi-agent `token_usage` always emitted 0, and correctness re-review of the merged fixes found additional error-path gaps (tracked in follow-up fixes).
**Decision:** Raise the LLM completion cap to 32,768 (named `MAX_TOKENS`; `finish_reason == "length"` stays a typed `LlmError`). Fold the merged hardening: diff truncation/pagination/transport taxonomy (#191); ingress warm client caching, bounded botocore retries/timeouts, stale-secret-on-refresh-failure and 401 for malformed/non-ASCII signatures (#192); worker mutex scoped to actual fan-out, released in `finally`, best-effort on completed reviews, plus typed HTTP transport mapping (#193); `SOCKET_READ_TIMEOUT_S` made the live LLM read timeout, stale-on-TTL config fallback, endpoint/fan-out fault typing, verifier latency and degraded-event ownership (#194); reconcile post-write best-effort isolation and guarded dead stored `comment_id` clearing (#195); multi-agent stage token usage rolled into worker review metrics (#197). Deploy via the `tf-llm-max-tokens` tag.
**Consequences:** Correctness/tests complete instead of truncating; worker review-metric `token_usage` now includes specialist/verifier/synthesizer tokens and degraded runs sum partial fan-out tokens + fallback single-pass tokens.
**Current truth:** `lambda/common/{diff,config,fanout,llm,reconcile,mutex,archive}.py`, `lambda/ingress_handler.py`, `lambda/worker_handler.py`, `terraform/compute.tf`, `ARCHITECTURE.md` §2.1/§2.3/§2.6–2.7/§3.3/§5.1/§5.3/§7–8.

## 2026-12-27 — Correctness re-review follow-ups: reconcile truncation guard, credential/endpoint validation, and transport/notice typing (PRs #198–#200, #202)

**Context:** A correctness re-review of the merged December 26–27 hardening (#191–#197) found remaining fail-open and misclassification gaps: a >1000-comment PR listing truncated at the pagination cap could make reconciliation see no marker and clear the stored id / POST a duplicate; invalid token/endpoint characters and non-ASCII endpoints lacked pre-transport rejection; worker GitHub transport errors could surface raw exceptions or leak a rejected token; `length` truncated output could fail without the failure-notice row.

**Decision:**
1. **Truncated listings (#198):** a >1000-comment listing that hits the pagination cap with no marker found fails closed with non-retryable `ReconcileError("list_truncated")`; it never clears a stored `comment_id` or POSTs a duplicate (a marker found in a truncated listing is still adopted/PATCHed).
2. **Token/endpoint validation (#199):** hydrated credential/endpoint values are checked for printable-ASCII/no-control characters at hydration (permanent `ConfigError`); LLM construction independently rejects non-ASCII/whitespace/malformed-port endpoints as `LlmError("bad_endpoint")`; diff transport `ValueError`s map to retryable `DiffError` `transport_error`.
3. **Transport/notice typing (#200):** worker GitHub `HTTPError` body/header reads and `HTTPException`/`OSError`/`ValueError` transport faults map to retryable typed failures; `length` truncated output joins `invalid_response` on the LLM_UNUSABLE notice row (RETRYING on first delivery, FINAL at the final queue attempt).
4. **ValueError narrowing (#202 / `41a4175`):** only invalid credential header material is classified 401/non-retryable; an invalid `Authorization` header (CR/LF/control/non-ASCII token) is rejected before transport as `GitHubError(401, "http_401")` without echoing the token, while other `Request`/`urlopen` `ValueError`s map to retryable `transport_error`.

**Consequences:** Reconcile never duplicates comments on very large PRs; bad credential/endpoint characters fail fast and deterministically; transport faults retry while invalid credential headers complete without leaking the token; truncated LLM output is never silently omitted from the failure notice; unrelated request/transport `ValueError`s no longer masquerade as non-retryable 401s.

**Current truth:** `lambda/common/reconcile.py`, `lambda/common/{config,llm,diff,failure_notice}.py`, `lambda/worker_handler.py`, `ARCHITECTURE.md` §2.3/§2.7/§3.3/§4.

## 2026-12-27 — Verifier blindness and evidence gate, code-owned Findings splice, finding cap, diff sent once

**Context:** An audit of the multi-agent prompts and `fanout.py` found five gaps: (1) the verifier prompt carried a `SPECIALIST_REASONING` block, letting unverified specialist narration influence falsification; (2) the diff was sent twice per leg (fenced in the system template and again as the user-message `diff_text`); (3) verified items and HIGH-severity kills stood on prompt contract alone — no mechanical check that the model cited an actual diff line, so an uncited verification or refuted-HIGH kill could pass through; (4) the merged survivor list was unbounded and could exceed `validate_comment`'s finding-bullet bound and discard the whole comment; (5) the synthesizer model rendered the `## Findings` section itself, leaving fidelity to prompt compliance and risking drift or duplicate rendering.

**Decision:**
1. **Verifier blindness:** `assemble_verifier_prompt` no longer takes `excerpts`; the verifier prompt carries one nonce (candidates block only). Specialist reasoning excerpts go only to the synthesizer's nonced reasoning block.
2. **Diff once:** specialist and verifier legs pass `diff_text=""` to the LLM callable; the diff lives only in the assembled system template (fenced-verbatim, four-backtick fence).
3. **Verifier evidence gate and kill policy:** `_route_verdict(validated, by_id, diff_text)` mechanically checks `_cites_diff_quote` (the note/kill_reason must OPEN with a balanced 1+-backtick code span whose whitespace-normalized content matches an added or context diff content line, or a >= 4 non-space-char substring of one; diff metadata, hunk headers, removed lines and trivial tokens fail). A `verified` item without a cited diff quote reroutes to `escalated` with the fixed `_UNVERIFIED_REROUTE_NOTE`. A HIGH-severity kill stands only with such a cited diff quote; an uncited HIGH kill reroutes to `escalated` (superseded by the entry below: no HIGH kill ever stands). MEDIUM/LOW kills keep the non-blank `kill_reason` rule. Reroutes preserve the model's reason when present else the fixed `_POLICY_REROUTE_NOTE`.
4. **Finding cap + omission note:** `cap_findings(merged)` keeps the top `DEFAULT_MAX_FINDINGS` by severity (stable ties keep dedupe location order; kept list preserves input order) and reports `omitted_n`; `render_findings_section(merged, *, omitted_n=0)` appends one code-owned non-bullet note ("Note: N additional finding(s) omitted from this comment." — never "lower-severity", since stable ties can drop a same-severity item). `_prepare_findings` is shared by the sequencer and `run_synthesizer`.
5. **Two-section synthesizer + code-spliced Findings:** the model emits only `## Summary` + `## Risk Notes`. `_parse_synth_sections` rejects missing, empty, out-of-order, or extra `##` headings (including a stale `## Findings`) and any markdown fence line as `FanoutDegraded("invalid_response", "synthesizer")`; `_compose_canonical_comment` splices the code-rendered `## Findings` between them, producing the three sections in `validate_comment` order.

**Consequences:** Prompt files `prompts/{verifier,synthesizer,specialist_correctness,specialist_security,specialist_tests}.md` changed. The pinned prompt hashes therefore trip `tests/model_evals/test_corpus_registry.py::test_trap_prompts_undegraded` (expected, left RED) until the upcoming new evaluation re-vets and updates the pin artifacts (`tests/model_evals/fixtures.py` `_PROMPT_SHAS`/`TRAP_VETTING`, `pinned_outputs.json`, `pinned_multi_agent.json`, `multi-pin-manifest.json`, `results/*` intentionally untouched in this change). A stale model reply echoing `## Findings` degrades the synthesizer stage to single-pass rather than splicing duplicate findings. Verified items now require cited diff evidence mechanically; no HIGH-severity kill ever stands (every HIGH kill reroutes to `escalated`, see the superseding entry below); the finding count can never exceed the validation bullet bound silently.

**Current truth:** `prompts/verifier.md`, `prompts/synthesizer.md`, `prompts/specialist_*.md`, `lambda/common/fanout.py`, `ARCHITECTURE.md` §5.1–5.2, `tests/unit/{test_verifier,test_synthesizer,test_fanout_sequencer,test_injection_delimiters,test_wave}.py`.

## 2026-12-27 — Superseding: HIGH-severity kills never stand in code

Supersedes the HIGH-kill clause of the evidence-gate entry above. `_route_verdict` reroutes **every** HIGH-severity kill to `escalated` regardless of whether `kill_reason` cites a diff quote: the diff is attacker-controlled content, so a quote found in it cannot be a hard safety boundary for suppressing a HIGH finding. Model reason is preserved as `escalation_reason` when present, else the fixed `_POLICY_REROUTE_NOTE`. The verified-item evidence gate (`_cites_diff_quote`) and the MEDIUM/LOW non-blank `kill_reason` rule are unchanged. `prompts/verifier.md` now states HIGH is never killed; `ARCHITECTURE.md` §5.1 states no HIGH-severity kill ever stands.

## 2026-12-28 — Prompt fragment refactor, specialist precision guidance, prompt_version prep

**Context:** The next model-eval re-vet needed a prompt cleanup before capture: the five fan-out prompts carried stale HLD/Constitution citations and "pinned contract" tags that mean nothing to the model, shared specialist boilerplate was duplicated across three files, specialist scopes had precision gaps approved by ora-2 (coverage-gap severity, behavior-change scope, correctness/security ownership, security scope additions, pre-existing-code do-not-flag, test recall terms), fan-out prompts had no version marker (the single-pass system prompt is v3), and the `escaped_like_pattern` trap fixture rendered syntactically invalid Python while the `python_int_overflow` vetting note cited a nonexistent correctness-scope rule.

**Decision:**
1. **Fragment-generated specialists (byte-neutral first commit):** `prompts/specialist_{correctness,security,tests}.md` are rendered by `tools/render_prompts.py` from `prompts/_src/*.md` templates plus `prompts/_src/specialist_common/*.md` single-line includes (no templating slots); `--check` runs in pre-commit and `tests/contracts/test_prompt_fragments.py` asserts committed prompts match rendering and no `_src` file enters the fan-out manifest. Verifier and synthesizer remain hand-written single files; `prompts/system_prompt.md` stays untouched (pinned v3).
2. **Prompt cleanup + precision guidance:** remove HLD-004/pinned-contract citations from the five fan-out prompts while keeping all behavioral constraints; apply the seven approved specialist content changes (tests coverage-gap never HIGH and diff-scoped coverage/recall rules; correctness evident-purpose/no-hypothetical-input bullets; correctness↔security ownership note in both; security crypto/fail-open/sensitive-output additions; pre-existing-code do-not-flag in security/tests; ambiguous mock wording fixed), convert the shared do-not-flag list to bullets so the shared accepted-residuals item fits every specialist, and widen the verifier candidate heading to "echo the assigned IDs verbatim".
3. **prompt_version prep:** each of the five fan-out prompts declares `prompt_version: v1` near the top (independent of `system_prompt.md`'s v3); `test_pin_provenance.py` asserts the header is present and non-empty. `_PROMPT_SHAS`, `prompt_vetting_record.json`, pinned outputs, and the manifest are deliberately not updated here.
4. **Trap fixture fix:** double the backslash literals in `escaped_like_pattern` so the rendered diff is valid Python that actually performs the escaped-LIKE sanitization; correct the `python_int_overflow` `TRAP_VETTING` avoidance note to cite arbitrary-precision CPython integers instead of a nonexistent fixed-width-type scope rule; add a registry test that trap new-file fixtures parse as Python. Trap ground truth and tracked pin/manifest artifacts unchanged.

**Consequences:** `prompts/_src` is the specialist-prompt source of truth (edit templates/fragments, regenerate, never hand-edit generated files). `tests/model_evals/test_corpus_registry.py::test_trap_prompts_undegraded` stays expected RED until the single combined re-vet binds the new prompt hashes/versions and re-captures pins; `_PROMPT_SHAS`, `prompt_vetting_record.json`, `pinned_outputs.json`, `multi-pin-manifest.json`, and pinned results remain intentionally untouched pending that re-vet.
**Current truth:** `prompts/_src/`, `prompts/specialist_{correctness,security,tests}.md`, `prompts/{verifier,synthesizer}.md`, `tools/render_prompts.py`, `tests/contracts/test_prompt_fragments.py`, `tests/model_evals/fixtures.py`, `tests/model_evals/test_pin_provenance.py`, `ARCHITECTURE.md` §5.1, `tests/model_evals/README.md`.

## 2026-12-28 — Eval-harness hardening merged (PRs #204–#207)

**Context:** Four eval-harness hardening PRs merged: prompt/verifier evidence gates (#204, already recorded 2026-12-27), corpus boundary/holdout/pin provenance (#205), capture transport/resume/rescore/socket guard (#206), and deterministic gates/kill-gate coverage/scorer validation (#207). The earlier harness let a capture-dependent `wrongful_kills == 0` over the observed runs read as a pass, hand-added `band_resolution` blocks masquerade as measured resolution, leaky fixture metadata hint at expected findings, and single-pass capture diverge from the production request path.
**Decision:**
1. **Corpus boundary (#205):** fixture PR titles/bodies are neutral (no id/category/hint/path leak, guarded by `test_corpus_leak.py`); `fixtures.HOLDOUT` is a separate disjoint 3-case registry never iterated by default capture/seeded scoring (`test_corpus_registry.py`); multi-agent prompt bindings recorded in `prompt_vetting_record.json` + `fixtures._PROMPT_SHAS` and bound to the manifest pin sha by `test_pin_provenance.py`, with `test_trap_prompts_undegraded` as the live prompt-bytes guard.
2. **Capture hardening (#206):** single-pass capture calls production `common.llm.review_diff` once per case with explicit `read_timeout_s`, `allowed_hosts=None`, single-attempt transport (no capture-side retry loop — typed `LlmError`s including `finish_reason == "length"` surface and are recorded per case; the SQS queue owns production retries), an informational request-shape fingerprint, record-and-continue per-case errors, vacuous-pin refusal, floor refusal, `--temperature` limited to production 0.2, and offline `--rescore` refusing error/vacuous/floor pins; multi-agent capture preserves per-invocation provenance and refuses incompatible `--resume`; pytest's offline socket guard blocks network access (live acceptance only by explicit opt-in).
3. **Scoring determinism (#207):** `scoring.py` adds an additive `path_only` diagnostic (a subset of `unparsable`; no verdict semantics move); recall/precision bands resolve deterministically from explicit same-state round records via `multi_agent_scoring.band_resolution_report` with centralized thresholds (missing/extra/ambiguous rounds resolve inconclusive, never pass); `t046_exit_scoring.py` recomputes resolution from `--prior-round` and ignores hand-added `band_resolution` blocks.
4. **Kill gate calibrated (#207, Mars ruling 2026-12-27, ruling 3):** a clean observed run set passes only with `kills_checked >= 3` AND full pre-registered subtle coverage (`subtle_checked >= subtle_expected`, with `subtle_expected` from configured `runs_per_case` × subtle manifests); shortfall is `inconclusive` and keeps effort `needs-mars-ruling`. This supersedes the earlier "deterministic 0-wrongful-kill bar over observed runs" reading (the 2026-09-30 review-1 disposition to the 2026-09-30 r6/r7 entry; capture-dependent `kills_checked` is no longer a valid pass basis). The r7 record flips to `inconclusive` pending the new-prompt eval. Synthesizer fidelity accounts for code-owned capped omissions (`omitted = min(declared_omitted, unmatched_survivors)`; `dropped = unmatched - omitted`).
**Consequences:** The r7 record now scores recall pass, precision pass (r6/r7 mean 0.0937 >= 0.08), wrongful-kills `inconclusive`, fidelity/floors pass → effort `needs-mars-ruling`; `t046-scoring.json` is reproducible from the manifest-verified pin + r6 prior round. `test_trap_prompts_undegraded` stays red until the new-prompt recapture and trap re-vet. Deferred residuals: live recapture + trap re-vet (operator-only), telemetry follow-up PR, and low-effort edges.
**Affected HLD:** §5.4 (and §5.1 for no-standing HIGH kills).
**Current truth:** `tests/model_evals/{README.md,capture.py,capture_multi_agent.py,scoring.py,multi_agent_scoring.py,t046_exit_scoring.py,prompt_vetting_record.json}`, `tests/model_evals/results/{t046-scoring.json,multi-pin-manifest.json}`, `tests/model_evals/{test_pin_provenance,test_corpus_registry,test_capture_robustness,test_t046_exit_scoring}.py`, `ARCHITECTURE.md` §5.4, `OPERATIONS.md` §6.

## 2026-12-28 — Pre-eval eval-harness changes: scoring, fixtures, multi-agent provenance/metrics, capture (PRs #215–#217 + capture branch)

**Context:** Before the next evaluation, the eval harness needed parity with the post-GLM prompt/model state and the fixes surfaced by the r7 adjudication. The old precision-uplift gate compared fresh runs against historical GLM pins and had two inconsistent exits (the D9 2026-09-29 ruling re-ratified +0.0608 as the accepted operating point while T071's contract kept a 0.08 rerun mean), capture still defaulted `--timeout-s` to 60 rather than the production 240 read timeout, holdout cases were unreachable, fixtures had defects that broke scoring or Python syntax, and scoring/multi-agent reports lacked provenance, noise-adjusted precision, and clean/decoy/severity diagnostics.

**Decision:**
1. **Both arms fresh in one session:** an evaluation pairs a fresh single-pass control arm and a fresh multi-agent treatment arm captured in the same session on the same hydrated model/config/fixtures (same session where feasible); both must record identical `corpus_fingerprint`, `request_shape_fingerprint`, prompts, model, and timeout. GLM-era pins and the historical r7/r6 record are historical-only, not controls.
2. **Non-inferiority pass criterion:** the next evaluation is pre-registered as non-inferiority vs the fresh same-model single-pass control — recall no regression; `precision_adj` not worse than the control within the pre-registered noise band — plus the existing floors, 0 wrongful kills, kill-gate coverage (`kills_checked >= 3` and full subtle coverage), and synthesizer-fidelity gates. This supersedes the D8 precision-uplift gate for the next evaluation, including both the D9 2026-09-29 re-ratification (+0.0608 accepted, gate 2 passing by ruling) and the T071 0.08 rerun-mean mechanics (r6/r7 precision pass at mean 0.0937); those GLM-era measured deltas stay historical-only.
3. **Adjudicated `acceptable_findings` and noise-only `precision_adj`:** after capture sign-off, per-case manifest `acceptable_findings` (exact normalized path + exact anchor line) mark unmatched in-diff findings as `accepted_additional`; they stay in raw `unlabeled`/`precision` but are excluded from `noise`. Precision is gated on noise via `precision_adj = hits / (hits + noise)`; fabricated findings always count as noise. Loose path-like `path:LINE` locators feed additive `detected_hits`/`recall_detected` only (strict `hits`/`recall` unchanged); severity confusion/agreement metrics added.
4. **Matcher hit-steal fix:** expected→found matching is best-rank — same path within `LINE_WINDOW`, minimum distance over the primary anchor and bounded in-body `line N`/`lines N-M` references, preferring non-coverage-note bullets (lead-phrase `no tests`/`missing tests`/`without tests`/`test coverage` demoted), then closest line, then comment order, single-use. This stops a tests-coverage note near the expected line stealing the hit from the actual defect bullet.
5. **Fixture defect fixes (#216, following #212):** the representative diff is cleaned of duplicated/dead added lines with a valid hunk; tests-gap fixtures define the imported names they call with line numbers shifted accordingly; `escaped_like_pattern` escaping is fixed so the rendered post-image is valid Python (no SyntaxError). Guards: `test_corpus_leak.py` scans diff code lines with a per-case staleness-guarded token allowlist; `test_corpus_registry.py` AST-parses every Python new-side post-image and checks tests-gap called-name binding. Prompt changes merged in #212 leave `test_corpus_registry.py::test_trap_prompts_undegraded` red until the combined recapture/re-vet.
6. **Provenance/fingerprints and resume guard:** `fixtures.REGISTRIES`, `fixtures.UnknownCaseError`, `fixtures.resolve`, and `fixtures.corpus_fingerprint` (sha256 over rendered production payloads of the named cases) make holdout reachable and fingerprinted. Single-pass pin meta and multi-agent pin/invocation meta record `corpus_fingerprint`, `request_shape_fingerprint`, `model`, `temperature`, `max_tokens`, `read_timeout_s`; multi `--resume` refuses provenance drift/missing fields (additive case top-ups validate prior invocation case lists against current fixture bytes). `t046_exit_scoring.py` adds `--pin`/`--base`, enforces shared model + `corpus_fingerprint`, treatment `prompt_shas` vs disk, and baseline `prompt_version`/`prompt_sha256` vs disk; prior-round provenance mismatch resolves ambiguous → inconclusive, with historical-only `--allow-unprovenanced-prior` (legacy r6) and `--allow-stale-provenance` (pre-provenance pin) recorded in `inputs`.
7. **Capture timeout default:** `--timeout-s` resolves production `llm._read_timeout_s()` by default (240 s; explicit override wins) and is recorded in pin meta, replacing the stale 60 s default.
8. **Holdout, eval arms, raw evidence:** `--cases all|seeded|holdout|<case-id>` (registry names and explicit ids resolved via `fixtures.REGISTRIES`/`fixtures.resolve`); explicit non-default selections are scored/gated on their captured scorable cases (no vacuous pass), while default `all`/`seeded` scoring keeps the frozen seeded vocabulary. `--eval-arm` writes a floor-failed pin with `meta.floors_passed=false` (no baseline, non-zero exit; `build_baseline_from_pin` refuses it for promotion). `--tag NAME` writes raw per-case `output`/`error`/`payload_sha256` evidence to `results/NAME-pin.json` and scores all captured cases.
9. **Report-only multi metrics:** `t046_exit_scoring.py` reports clean-case findings/kills, content-matched trap decoy proposed/survived, and severity inflation/flip rate; these are diagnostics, not gates.

**Consequences:** Docs (`tests/model_evals/README.md`, `OPERATIONS.md` §6, `ARCHITECTURE.md` §5.4) match the pre-eval harness; capture, combined trap re-vet, and the fresh both-arms evaluation remain operator work, and `test_trap_prompts_undegraded` stays expected red until that combined re-vet lands. Historical report regeneration requires both `--allow-stale-provenance` and `--allow-unprovenanced-prior`; fresh evaluation must not use them.
**Current truth:** `tests/model_evals/{scoring.py,fixtures.py,capture.py,capture_multi_agent.py,multi_agent_scoring.py,t046_exit_scoring.py}`, `tests/model_evals/{test_scoring,test_corpus_leak,test_corpus_registry,test_capture_provenance,test_capture_resume,test_capture_multi_agent,test_multi_agent_scoring,test_t046_exit_scoring}.py`, `tests/model_evals/results/{baseline.json,t046-scoring.json}`, `tests/model_evals/README.md`, `OPERATIONS.md` §6, `ARCHITECTURE.md` §5.4.
