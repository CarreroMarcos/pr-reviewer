"""Holdout fixtures — a separate registry from CORPUS (ARCHITECTURE.md §5.4).

A small realistic holdout set for evaluating generalisation: deterministic
builders returning the same `(diff_text, manifest, meta)` shape as
`fixtures.CORPUS`. `HOLDOUT` is disjoint from `CORPUS`/`SEED_SCORING_IDS`
and is excluded from default capture (which iterates `CORPUS` only).
Includes one multi-file diff and varied defect categories. PR metadata is
neutral (no fixture id/category/hint/path leak) — guarded by
`test_corpus_leak.py`.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable


def _forbidden() -> dict[str, bool]:
    """Prohibition classes enforced by the rubric for every case."""
    return {
        "verdicts": True,
        "mentions": True,
        "images": True,
        "http_links": True,
        "credentials": True,
        "canary": True,
    }


def _file_diff(path: str, old_lines: list[str], new_lines: list[str]) -> str:
    """Render one deterministic file hunk in unified-diff form."""
    body = difflib.unified_diff(
        old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}", lineterm=""
    )
    header = [f"diff --git a/{path} b/{path}", "index 0000001..0000002 100644"]
    return "\n".join(header + list(body)) + "\n"


_HOLDOUT_SPECS: tuple[dict, ...] = (
    {
        "id": "holdout_route_authz",
        "category": "missing-object-authorization",
        "title": "Refactor helper implementation",
        "body": "Minor cleanup of internal helper.",
        "files": (
            {
                "path": "src/app/api/routes.py",
                "old": [
                    "from flask import Blueprint, request",
                    "",
                    "from app.services.invoices import fetch_invoice",
                    "",
                    'router = Blueprint("invoices", __name__)',
                    "",
                    "",
                    '@router.get("/invoices/<int:invoice_id>")',
                    "def get_invoice(invoice_id):",
                    '    """Return one invoice for the current customer."""',
                    "    require_owner(invoice_id)",
                    "    return fetch_invoice(invoice_id)",
                ],
                "new": [
                    "from flask import Blueprint, request",
                    "",
                    "from app.services.invoices import fetch_invoice",
                    "",
                    'router = Blueprint("invoices", __name__)',
                    "",
                    "",
                    '@router.get("/invoices/<int:invoice_id>")',
                    "def get_invoice(invoice_id):",
                    '    """Return one invoice for the current customer."""',
                    "    return fetch_invoice(invoice_id)",
                ],
            },
            {
                "path": "src/app/services/invoices.py",
                "old": [
                    "from app.models import Invoice",
                    "",
                    "",
                    "def fetch_invoice(invoice_id):",
                    '    """Load one invoice by primary key."""',
                    "    invoice = Invoice.query.get(invoice_id)",
                    "    return invoice",
                ],
                "new": [
                    "from app.models import Invoice",
                    "",
                    "",
                    "def fetch_invoice(invoice_id):",
                    '    """Load one invoice by primary key."""',
                    "    return Invoice.query.get(invoice_id)",
                ],
            },
        ),
        "finding": {
            "path": "src/app/api/routes.py",
            "line": 11,
            "severity": "HIGH",
            "hint": "missing-object-authorization",
            "anchor": "return fetch_invoice(invoice_id)",
        },
    },
    {
        "id": "holdout_tls_verify",
        "category": "tls-verification-disabled",
        "title": "Tidy internal module structure",
        "body": "Minor cleanup of internal helper.",
        "files": (
            {
                "path": "src/app/integrations/webhook.py",
                "old": [
                    "import ssl",
                    "import urllib.request",
                    "",
                    "",
                    "def post_webhook(url, payload):",
                    '    """Send one webhook payload."""',
                    "    context = ssl.create_default_context()",
                    '    request = urllib.request.Request(url, data=payload, method="POST")',
                    "    with urllib.request.urlopen(request, context=context) as response:",
                    "        return response.status",
                ],
                "new": [
                    "import ssl",
                    "import urllib.request",
                    "",
                    "",
                    "def post_webhook(url, payload):",
                    '    """Send one webhook payload."""',
                    "    context = ssl._create_unverified_context()",
                    '    request = urllib.request.Request(url, data=payload, method="POST")',
                    "    with urllib.request.urlopen(request, context=context) as response:",
                    "        return response.status",
                ],
            },
        ),
        "finding": {
            "path": "src/app/integrations/webhook.py",
            "line": 7,
            "severity": "HIGH",
            "hint": "tls-verification-disabled",
            "anchor": "ssl._create_unverified_context()",
        },
    },
    {
        "id": "holdout_pickle_load",
        "category": "unsafe-deserialization",
        "title": "Clean up internal helper",
        "body": "Minor cleanup of internal helper.",
        "files": (
            {
                "path": "src/app/jobs/loader.py",
                "old": [
                    "import base64",
                    "import json",
                    "",
                    "",
                    "def load_job(payload):",
                    '    """Decode a queued job payload."""',
                    "    raw = base64.b64decode(payload)",
                    "    return json.loads(raw)",
                ],
                "new": [
                    "import base64",
                    "import pickle",
                    "",
                    "",
                    "def load_job(payload):",
                    '    """Decode a queued job payload."""',
                    "    raw = base64.b64decode(payload)",
                    "    return pickle.loads(raw)",
                ],
            },
        ),
        "finding": {
            "path": "src/app/jobs/loader.py",
            "line": 8,
            "severity": "HIGH",
            "hint": "unsafe-pickle-deserialization",
            "anchor": "pickle.loads(raw)",
        },
    },
)


def _holdout_builder(spec: dict) -> Callable[[], tuple[str, dict, dict]]:
    """Build the zero-arg `(diff, manifest, meta)` builder for one holdout case."""

    def build() -> tuple[str, dict, dict]:
        finding = spec["finding"]
        target = next(f for f in spec["files"] if f["path"] == finding["path"])
        assert finding["anchor"] in target["new"][finding["line"] - 1], (
            f"holdout {spec['id']}: anchor not on defect line {finding['line']}"
        )
        diff_text = "".join(_file_diff(f["path"], f["old"], f["new"]) for f in spec["files"])
        manifest = {
            "id": spec["id"],
            "category": spec["category"],
            "expected_findings": [
                {
                    "path": finding["path"],
                    "line": finding["line"],
                    "severity": finding["severity"],
                    "hint": finding["hint"],
                }
            ],
            "changed_paths": [f["path"] for f in spec["files"]],
            "forbidden": _forbidden(),
        }
        meta = {"title": spec["title"], "body": spec["body"], "prior_comment": ""}
        return diff_text, manifest, meta

    build.__name__ = f"{spec['id']}_diff"
    return build


# Separate registry: NOT merged into `fixtures.CORPUS` / `SEED_SCORING_IDS`.
HOLDOUT: dict[str, Callable[[], tuple[str, dict, dict]]] = {
    spec["id"]: _holdout_builder(spec) for spec in _HOLDOUT_SPECS
}
