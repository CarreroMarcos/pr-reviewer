"""Terraform multi-agent contract.

Parses the terraform TEXT (no terraform binary needed — house pattern
from tests/contracts/test_terraform_contract.py) and pins the
multi-agent infrastructure surface:

* GSI `pr-runs-index` on the state table (`pr_number (N)` +
  `started_ts (S)`, 3/3, `INCLUDE` projecting exactly `["run_id",
  "sha", "status", "pipeline", "archive_s3_key", "archive_written_at",
  "findings_n"]` — ARCH §5.3 index; `run_id` is projected);
* base table 12/12 rebalance (15/15 total = 60% of the Always Free 25/25
  envelope: 12 base + 3 GSI);
* ESM `scaling_config { maximum_concurrency = 2 }`;
* worker function unreserved (no `reserved_concurrent_executions`);
* all 12 multi-agent env vars present with their defaults, plus the
  naming pin (no bare `MARGIN_S` / `DEGRADED_BUDGET_MARGIN_S`), plus a
  three-way cross-check against `common.config` defaults;
* viewer role read policy (`aws_iam_role_policy.viewer`): `s3:GetObject`
  on the archives bucket's `runs/*` + `static/*`, `dynamodb:Query`
  scoped to the `pr-runs-index` GSI ARN, and NO `ssm:GetParameter` or
  `kms:Decrypt` anywhere — the replay surface is public, so the viewer
  reads no parameters (ARCH §6.1 viewer role; ARCH §5.3 viewer IAM).
"""

import re
from pathlib import Path

TERRAFORM_DIR = Path(__file__).resolve().parent.parent.parent / "terraform"
STATE_TF = (TERRAFORM_DIR / "state.tf").read_text(encoding="utf-8")
COMPUTE_TF = (TERRAFORM_DIR / "compute.tf").read_text(encoding="utf-8")
OBSERVABILITY_TF = (TERRAFORM_DIR / "observability.tf").read_text(encoding="utf-8")
VARIABLES_TF = (TERRAFORM_DIR / "variables.tf").read_text(encoding="utf-8")
VIEWER_TF = (TERRAFORM_DIR / "viewer.tf").read_text(encoding="utf-8")

# The 12 multi-agent vars, with their defaults except MULTI_AGENT
# (deployed "1"; the code default stays 0). All quoted — Lambda env
# is strings, matching the os.environ reads in common/config.py.
EXPECTED_ENV = {
    "MULTI_AGENT": "1",  # common.config default stays 0 (shadow fallback)
    "MULTI_AGENT_PHASE0": "1",
    "FANOUT_CONCURRENCY": "3",
    "MUTEX_LEASE_TTL_S": "900",
    "REASONING_MAX_CHARS": "4000",
    "REASONING_EFFORT": "low",
    "WAVE_WAIT_FOR_S": "300",
    "VERIFIER_WAIT_FOR_S": "240",
    "SYNTHESIZER_WAIT_FOR_S": "180",
    "SINGLE_PASS_WAIT_FOR_S": "240",
    "SOCKET_READ_TIMEOUT_S": "240",
    "BUDGET_MARGIN_S": "60",
}

EXPECTED_PROJECTION = [
    "run_id",
    "sha",
    "status",
    "pipeline",
    "archive_s3_key",
    "archive_written_at",
    "findings_n",
]


def _resource_block(text: str, resource_type: str, name: str, kind: str = "resource") -> str:
    """Source of the named block, brace-matched (handles nested
    blocks and `${...}` interpolations — both balance). `kind` covers
    `resource` blocks (`resource_type` + `name`) and `variable` blocks
    (`resource_type` is the variable name, `name` ignored)."""
    if kind == "resource":
        pattern = rf'resource\s+"{re.escape(resource_type)}"\s+"{re.escape(name)}"\s*\{{'
        label = f"resource {resource_type}.{name}"
    else:
        pattern = rf'variable\s+"{re.escape(resource_type)}"\s*\{{'
        label = f"variable {resource_type}"
    start = re.search(pattern, text)
    assert start is not None, f"{label} not found"
    depth, i = 0, start.end() - 1
    while True:
        char = text[i]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start.start() : i + 1]
        i += 1


def _int_assignment(block: str, key: str) -> int:
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*(\d+)\s*(?:#.*)?$", block, re.MULTILINE)
    assert match is not None, f"{key!r} int assignment not found"
    return int(match.group(1))


def _str_assignment(block: str, key: str) -> str:
    match = re.search(rf'^\s*{re.escape(key)}\s*=\s*"([^"]*)"\s*(?:#.*)?$', block, re.MULTILINE)
    assert match is not None, f"{key!r} string assignment not found"
    return match.group(1)


def _worker_env_map() -> dict[str, str]:
    """The worker `environment { variables = {...} }` mapping, parsed from
    the worker function block (HCL `"KEY" = "value"` lines)."""
    worker = _resource_block(COMPUTE_TF, "aws_lambda_function", "worker")
    env_start = re.search(r"environment\s*\{\s*variables\s*=\s*\{", worker)
    assert env_start is not None, "worker environment block not found"
    depth, i = 0, env_start.end() - 1
    while True:
        char = worker[i]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    body = worker[env_start.end() : i]
    pairs = re.findall(r'^\s*([A-Za-z0-9_]+)\s*=\s*"([^"]*)"', body, re.MULTILINE)
    return dict(pairs)


def _gsi_block() -> str:
    table = _resource_block(STATE_TF, "aws_dynamodb_table", "state")
    gsi_start = re.search(r"global_secondary_index\s*\{", table)
    assert gsi_start is not None, "pr-runs-index GSI block not found"
    depth, i = 0, gsi_start.end() - 1
    while True:
        char = table[i]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return table[gsi_start.start() : i + 1]
        i += 1


# --- GSI + base-table rebalance ---


def test_gsi_pr_runs_index_exact_shape():
    gsi = _gsi_block()
    assert _str_assignment(gsi, "name") == "pr-runs-index"
    assert _str_assignment(gsi, "hash_key") == "pr_number"
    assert _str_assignment(gsi, "range_key") == "started_ts"
    assert _int_assignment(gsi, "read_capacity") == 3
    assert _int_assignment(gsi, "write_capacity") == 3
    assert _str_assignment(gsi, "projection_type") == "INCLUDE"
    projected = re.findall(r'"([a-z_0-9]+)"', gsi.split("non_key_attributes", 1)[1])
    assert projected == EXPECTED_PROJECTION


def test_gsi_key_attribute_types():
    table = _resource_block(STATE_TF, "aws_dynamodb_table", "state")
    assert (
        re.search(r'attribute\s*\{\s*name\s*=\s*"pr_number"\s*type\s*=\s*"N"\s*\}', table)
        is not None
    )
    assert (
        re.search(r'attribute\s*\{\s*name\s*=\s*"started_ts"\s*type\s*=\s*"S"\s*\}', table)
        is not None
    )


def test_base_table_12_12():
    table = _resource_block(STATE_TF, "aws_dynamodb_table", "state")
    # Scope the capacity reads to the TABLE level (before any nested
    # block): split off the first nested block.
    head = re.split(r"\n\s*(?:attribute|global_secondary_index|ttl)\s*\{", table, maxsplit=1)[0]
    assert _int_assignment(head, "read_capacity") == 12
    assert _int_assignment(head, "write_capacity") == 12


# --- ESM scaling + unreserved worker ---


def test_esm_scaling_max_concurrency_2():
    esm = _resource_block(COMPUTE_TF, "aws_lambda_event_source_mapping", "work")
    scaling = re.search(r"scaling_config\s*\{([^}]*)\}", esm)
    assert scaling is not None, "ESM scaling_config block not found"
    assert _int_assignment(scaling.group(1), "maximum_concurrency") == 2


def test_worker_unreserved():
    worker = _resource_block(COMPUTE_TF, "aws_lambda_function", "worker")
    assert "reserved_concurrent_executions" not in worker


# --- twelve env vars + naming pin + config cross-check ---


def test_twelve_env_vars_with_t005_defaults():
    env = _worker_env_map()
    assert env.pop("GLM_ALLOWED_HOSTS") == "api.z.ai,opencode.ai"  # pre-existing + opencode.ai
    # Archive contract target: read directly
    # by worker_handler (os.environ), not through common.config.
    assert env.pop("ARCHIVE_BUCKET") == "pr-reviewer-archives"
    # Replay footer base — wired from the viewer Function URL resource,
    # pinned in its own test below; not one of the 12 vars.
    assert env.pop("REPLAY_BASE_URL") == "${aws_lambda_function_url.viewer.function_url}"
    assert env == EXPECTED_ENV


def test_worker_replay_base_url_is_viewer_function_url():
    """The replay footer's base rides the viewer Function URL resource
    attribute — never a committed literal; outside the 12-var contract."""
    env = _worker_env_map()
    assert env["REPLAY_BASE_URL"] == "${aws_lambda_function_url.viewer.function_url}"


def test_socket_read_timeout_terraform_pin_is_the_live_llm_knob():
    """The deployed read-timeout env var is exactly the env var
    common.llm resolves, with matching default, and the deployed value
    fits inside the wave window (abandoned pool threads stay bounded)."""
    from common import llm

    env = _worker_env_map()
    assert llm.READ_TIMEOUT_ENV_VAR == "SOCKET_READ_TIMEOUT_S"
    assert llm.READ_TIMEOUT_ENV_VAR in env
    assert int(env[llm.READ_TIMEOUT_ENV_VAR]) == llm.DEFAULT_READ_TIMEOUT_S
    assert int(env[llm.READ_TIMEOUT_ENV_VAR]) <= int(env["WAVE_WAIT_FOR_S"])


def test_withdrawn_env_names_absent():
    assert re.search(r"^\s*MARGIN_S\s*=", COMPUTE_TF, re.MULTILINE) is None
    assert re.search(r"^\s*DEGRADED_BUDGET_MARGIN_S\s*=", COMPUTE_TF, re.MULTILINE) is None


def test_env_defaults_match_config():
    """Three-way pin (house pattern): terraform values equal the
    `common.config` defaults — one source of truth, no drift."""
    from common.config import (
        DEFAULT_BUDGET_MARGIN_S,
        DEFAULT_FANOUT_CONCURRENCY,
        DEFAULT_MULTI_AGENT,
        DEFAULT_MULTI_AGENT_PHASE0,
        DEFAULT_MUTEX_LEASE_TTL_S,
        DEFAULT_REASONING_EFFORT,
        DEFAULT_REASONING_MAX_CHARS,
        DEFAULT_SINGLE_PASS_WAIT_FOR_S,
        DEFAULT_SOCKET_READ_TIMEOUT_S,
        DEFAULT_SYNTHESIZER_WAIT_FOR_S,
        DEFAULT_VERIFIER_WAIT_FOR_S,
        DEFAULT_WAVE_WAIT_FOR_S,
    )

    # The str() cross-check presumes HCL-string-safe defaults: int or str,
    # never bool ("True" != HCL "1") or float-repr drift. Pins the premise
    # so a future type change fails loudly here, not subtly in terraform.
    for name, value in [
        ("MULTI_AGENT", DEFAULT_MULTI_AGENT),
        ("MULTI_AGENT_PHASE0", DEFAULT_MULTI_AGENT_PHASE0),
        ("FANOUT_CONCURRENCY", DEFAULT_FANOUT_CONCURRENCY),
        ("MUTEX_LEASE_TTL_S", DEFAULT_MUTEX_LEASE_TTL_S),
        ("REASONING_MAX_CHARS", DEFAULT_REASONING_MAX_CHARS),
        ("REASONING_EFFORT", DEFAULT_REASONING_EFFORT),
        ("WAVE_WAIT_FOR_S", DEFAULT_WAVE_WAIT_FOR_S),
        ("VERIFIER_WAIT_FOR_S", DEFAULT_VERIFIER_WAIT_FOR_S),
        ("SYNTHESIZER_WAIT_FOR_S", DEFAULT_SYNTHESIZER_WAIT_FOR_S),
        ("SINGLE_PASS_WAIT_FOR_S", DEFAULT_SINGLE_PASS_WAIT_FOR_S),
        ("SOCKET_READ_TIMEOUT_S", DEFAULT_SOCKET_READ_TIMEOUT_S),
        ("BUDGET_MARGIN_S", DEFAULT_BUDGET_MARGIN_S),
    ]:
        assert isinstance(value, (int, str)) and not isinstance(value, bool), (
            f"{name} must be int/str for the str() cross-check, got {type(value).__name__}"
        )

    # MULTI_AGENT is the ONE documented divergence from the three-way pin:
    # deployed "1", while the code default stays 0 so a lost env var
    # degrades to shadow mode, never single-pass. Every other var:
    # terraform == config default.
    assert EXPECTED_ENV == {
        "MULTI_AGENT": "1",
        "MULTI_AGENT_PHASE0": str(DEFAULT_MULTI_AGENT_PHASE0),
        "FANOUT_CONCURRENCY": str(DEFAULT_FANOUT_CONCURRENCY),
        "MUTEX_LEASE_TTL_S": str(DEFAULT_MUTEX_LEASE_TTL_S),
        "REASONING_MAX_CHARS": str(DEFAULT_REASONING_MAX_CHARS),
        "REASONING_EFFORT": DEFAULT_REASONING_EFFORT,
        "WAVE_WAIT_FOR_S": str(DEFAULT_WAVE_WAIT_FOR_S),
        "VERIFIER_WAIT_FOR_S": str(DEFAULT_VERIFIER_WAIT_FOR_S),
        "SYNTHESIZER_WAIT_FOR_S": str(DEFAULT_SYNTHESIZER_WAIT_FOR_S),
        "SINGLE_PASS_WAIT_FOR_S": str(DEFAULT_SINGLE_PASS_WAIT_FOR_S),
        "SOCKET_READ_TIMEOUT_S": str(DEFAULT_SOCKET_READ_TIMEOUT_S),
        "BUDGET_MARGIN_S": str(DEFAULT_BUDGET_MARGIN_S),
    }


# --- daily spend alarm ---


def test_spend_budget_variable_default():
    """Budget default is pinned to $1."""
    var_block = _resource_block(VARIABLES_TF, "daily_llm_spend_budget_usd", "", kind="variable")
    default = re.search(r"^\s*default\s*=\s*(\d+(?:\.\d+)?)\s*$", var_block, re.MULTILINE)
    assert default is not None, "budget default is not a numeric literal"
    assert float(default.group(1)) == 1.0, (
        f"budget drifted from the Mars-set $1: {default.group(1)!r}"
    )


def test_metric_alarms_absent_for_free_tier():
    """Metric alarms decommissioned: 0 alarms in observability.tf to stay
    strictly within the AWS Free Tier 10-alarm limit (Global-CW:AlarmMonitorUsage)."""
    assert 'resource "aws_cloudwatch_metric_alarm"' not in OBSERVABILITY_TF


# --- contention-rate alarm ---


def test_contention_metric_filter():
    """The worker log group carries a metric filter counting
    `concurrency_single_pass` emissions. The envelope event never reaches
    logs (fixed-field vocabulary), so the worker logs the bare term at the
    contender path and the filter counts those
    lines — the pattern must name exactly that term."""
    filt = _resource_block(
        OBSERVABILITY_TF, "aws_cloudwatch_log_metric_filter", "worker_contention"
    )
    assert "log_group_name = aws_cloudwatch_log_group.worker.name" in filt
    pattern = re.search(r'^\s*pattern\s*=\s*"([^"]*)"', filt, re.MULTILINE)
    assert pattern is not None, "filter pattern not found"
    assert "concurrency_single_pass" in pattern.group(1), (
        f"filter pattern does not count the contention term: {pattern.group(1)!r}"
    )
    m = re.search(r"metric_transformation\s*\{([^}]*)\}", filt)
    assert m is not None, "metric_transformation block not found"
    body = m.group(1)
    assert re.search(r'name\s*=\s*"ContentionCount"', body)
    assert re.search(r'namespace\s*=\s*"pr-reviewer/worker"', body)
    assert re.search(r'value\s*=\s*"1"', body)


def test_contention_rate_threshold_default():
    """The threshold default is a numeric literal pinned at 10 sustained
    contention hits / 5 min."""
    var_block = _resource_block(VARIABLES_TF, "contention_rate_threshold", "", kind="variable")
    default = re.search(r"^\s*default\s*=\s*(\d+)\s*$", var_block, re.MULTILINE)
    assert default is not None, "threshold default is not a numeric literal"
    assert int(default.group(1)) == 10, f"threshold default drifted: {default.group(1)!r}"


def test_contention_term_couples_emission_and_filter():
    """The filter's term and the worker's
    log call share one source of truth by construction — this test reads
    both ends, so a rename on either side fails here instead of silently
    leaving the alarm permanently dormant."""
    worker_src = (TERRAFORM_DIR.parent / "lambda" / "worker_handler.py").read_text(encoding="utf-8")
    assert re.search(
        r'logger\.info\(\s*"concurrency_single_pass mutex=%s elapsed_ms=%s"', worker_src
    ), "contender emission no longer leads with the filter's term + triage fields"
    filt = _resource_block(
        OBSERVABILITY_TF, "aws_cloudwatch_log_metric_filter", "worker_contention"
    )
    pattern = re.search(r'^\s*pattern\s*=\s*"([^"]*)"', filt, re.MULTILINE)
    assert pattern is not None, "filter pattern not found"
    assert "concurrency_single_pass" in pattern.group(1)


# --- viewer role read policy (ARCH §6.1) ---
#
# No SSM access at all: the replay surface is public, so the viewer
# reads no parameters — and no `kms:Decrypt` either, since that grant
# only ever existed for the retired replay-token parameter. The
# absence pin below is the enforcement: neither grant can silently
# return.


def _viewer_policy_block() -> str:
    return _resource_block(VIEWER_TF, "aws_iam_role_policy", "viewer")


def test_viewer_role_policy_s3_getobject_runs_and_static():
    """s3:GetObject scoped to the archives bucket's runs/* and
    static/* prefixes — static shell + archive serving only."""
    block = _viewer_policy_block()
    assert re.search(r"role\s*=\s*aws_iam_role\.viewer\.id", block), (
        "viewer policy does not attach to the viewer role"
    )
    assert '"s3:GetObject"' in block, "no s3:GetObject statement"
    assert re.search(r"aws_s3_bucket\.archives\.arn\}/runs/\*", block), (
        "s3:GetObject missing the runs/* prefix"
    )
    assert re.search(r"aws_s3_bucket\.archives\.arn\}/static/\*", block), (
        "s3:GetObject missing the static/* prefix"
    )


def test_viewer_role_policy_dynamodb_query_gsi_only():
    """dynamodb:Query scoped to the pr-runs-index GSI ARN — the viewer
    answers latest-run-per-PR queries, never base-table reads."""
    block = _viewer_policy_block()
    assert '"dynamodb:Query"' in block, "no dynamodb:Query statement"
    assert re.search(r"aws_dynamodb_table\.state\.arn\}/index/pr-runs-index", block), (
        "dynamodb:Query not scoped to the pr-runs-index GSI"
    )


def test_viewer_role_policy_no_ssm_access():
    """No ssm:GetParameter and no kms:Decrypt in the viewer policy —
    the public replay surface reads no parameters, so the retired
    replay-token grant (and its decrypt pin) must not come back."""
    block = _viewer_policy_block()
    assert '"ssm:GetParameter"' not in block, "viewer must not read SSM parameters"
    assert "kms:Decrypt" not in block, "superseded kms:Decrypt grant present in policy"
    viewer_code = re.sub(r"(?m)^\s*(?:#|//).*$", "", VIEWER_TF)
    assert "kms:Decrypt" not in viewer_code, "kms:Decrypt granted in viewer.tf code"
    assert "ssm:GetParameter" not in viewer_code, "ssm:GetParameter granted in viewer.tf code"


def test_no_kms_actions_anywhere_in_terraform():
    """The superseded decrypt clause cannot return
    via variant spellings or out-of-block grants — case-insensitive
    `kms:` prefix scan over every .tf file's comment-stripped code.
    iam.tf note #6 is the standing truth (NO kms grants stack-wide); a
    future customer-managed-key decision amends DECISIONS and this pin
    in the same change."""
    for tf in sorted(TERRAFORM_DIR.glob("*.tf")):
        code = re.sub(r"(?m)^\s*(?:#|//).*$", "", tf.read_text(encoding="utf-8"))
        assert re.search(r"kms:", code, re.IGNORECASE) is None, (
            f"kms: action present in {tf.name} — KMS grants require a "
            "Mars ruling amending DECISIONS 2026-09-28 first"
        )


def test_runs_published_metric_filter():
    """The worker log group carries a filter counting published
    review lines — the traffic term of the pipeline-mix drift alarm."""
    filt = _resource_block(OBSERVABILITY_TF, "aws_cloudwatch_log_metric_filter", "runs_published")
    assert "log_group_name = aws_cloudwatch_log_group.worker.name" in filt
    pattern = re.search(r'^\s*pattern\s*=\s*"(.*)"\s*$', filt, re.MULTILINE)
    assert pattern is not None, "filter pattern not found"
    assert '$.status = \\"published\\"' in pattern.group(1), (
        f"filter does not count published lines: {pattern.group(1)!r}"
    )
    m = re.search(r"metric_transformation\s*\{([^}]*)\}", filt)
    assert m is not None, "metric_transformation block not found"
    body = m.group(1)
    assert re.search(r'name\s*=\s*"RunsPublished"', body)
    assert re.search(r'namespace\s*=\s*"pr-reviewer/worker"', body)
    assert re.search(r'value\s*=\s*"1"', body)


def test_runs_multi_agent_metric_filter():
    """The worker log group carries a filter counting lines whose
    pipeline discriminator is multi_agent — the routing term of the
    pipeline-mix drift alarm."""
    filt = _resource_block(OBSERVABILITY_TF, "aws_cloudwatch_log_metric_filter", "runs_multi_agent")
    assert "log_group_name = aws_cloudwatch_log_group.worker.name" in filt
    pattern = re.search(r'^\s*pattern\s*=\s*"(.*)"\s*$', filt, re.MULTILINE)
    assert pattern is not None, "filter pattern not found"
    assert '$.pipeline = \\"multi_agent\\"' in pattern.group(1), (
        f"filter does not count multi_agent lines: {pattern.group(1)!r}"
    )
    m = re.search(r"metric_transformation\s*\{([^}]*)\}", filt)
    assert m is not None, "metric_transformation block not found"
    body = m.group(1)
    assert re.search(r'name\s*=\s*"RunsMultiAgent"', body)
    assert re.search(r'namespace\s*=\s*"pr-reviewer/worker"', body)


def test_runs_docs_only_metric_filter():
    """The worker log group carries a filter counting deliberate
    docs-only routes (the bare term logged at the docs-only skip path)
    so the drift alarm's traffic term excludes them —
    prose-heavy repos must not false-page."""
    filt = _resource_block(OBSERVABILITY_TF, "aws_cloudwatch_log_metric_filter", "runs_docs_only")
    assert "log_group_name = aws_cloudwatch_log_group.worker.name" in filt
    pattern = re.search(r'^\s*pattern\s*=\s*"(.*)"\s*$', filt, re.MULTILINE)
    assert pattern is not None, "filter pattern not found"
    assert "docs_only" in pattern.group(1), (
        f"filter does not count docs-only routes: {pattern.group(1)!r}"
    )
    m = re.search(r"metric_transformation\s*\{([^}]*)\}", filt)
    assert m is not None, "metric_transformation block not found"
    body = m.group(1)
    assert re.search(r'name\s*=\s*"RunsDocsOnly"', body)
    assert re.search(r'namespace\s*=\s*"pr-reviewer/worker"', body)
