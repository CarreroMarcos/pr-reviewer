"""Shared SSM credential hydration for the out-of-band eval harnesses.

One copy of the endpoint/API-key/model lookup used by `capture.py`,
`capture_multi_agent.py`, and `probe_concurrency.py`; stdlib + boto3 only.
Callers keep the returned values out of logs and exception messages — the
API key is credential material and never printed.

CI never calls this: tests stub the credential seam or inject a fake
`_creds`. Live captures are human-run after `aws login` + exported creds.
"""

from __future__ import annotations

REGION = "us-west-2"
ENDPOINT_PARAM = "/pr-reviewer/glm-endpoint"
API_KEY_PARAM = "/pr-reviewer/glm-api-key"
MODEL_PARAM = "/pr-reviewer/glm-model"


def read_ssm() -> tuple[str, str, str]:
    """Read (endpoint, api_key, model) from SSM — single call each.

    boto3/SSM failures propagate (a total credential failure raises before
    any capture loop writes anything). The API key is never included in an
    error message or log line.
    """
    import boto3

    ssm = boto3.client("ssm", region_name=REGION)

    def get(name: str) -> str:
        return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]

    return (
        get(ENDPOINT_PARAM),
        get(API_KEY_PARAM),
        get(MODEL_PARAM),
    )
