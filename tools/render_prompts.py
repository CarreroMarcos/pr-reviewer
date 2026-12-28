#!/usr/bin/env python3
"""Render generated specialist prompts from `prompts/_src` fragments.

The three specialist prompts (`specialist_correctness.md`,
`specialist_security.md`, `specialist_tests.md`) are generated from
templates in `prompts/_src/` that pull shared text from
`prompts/_src/specialist_common/` via single-line include markers:

    <!-- include: specialist_common/role.md -->

Rendering is a single pass of line replacement with no templating slots:
an include line is replaced by the fragment's exact bytes, so unrelated
`{{PLACEHOLDER}}` text (e.g. `{{DIFF}}`) is never touched.

Usage:
    python tools/render_prompts.py          # write generated prompts
    python tools/render_prompts.py --check  # exit non-zero on drift
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = REPO_ROOT / "prompts"
SRC_DIR = PROMPTS_DIR / "_src"

TEMPLATE_NAMES: tuple[str, ...] = (
    "specialist_correctness",
    "specialist_security",
    "specialist_tests",
)

_INCLUDE_RE = re.compile(r"^<!--\s*include:\s*([A-Za-z0-9_./-]+)\s*-->$")


class PromptRenderError(ValueError):
    """A template include line is malformed or points outside `_src`."""


def _read_fragment(include_path: str, template_name: str) -> str:
    fragment = (SRC_DIR / include_path).resolve()
    try:
        fragment.relative_to(SRC_DIR.resolve())
    except ValueError as exc:
        raise PromptRenderError(
            f"{template_name}: include path escapes prompts/_src: {include_path!r}"
        ) from exc
    try:
        text = fragment.read_text(encoding="utf-8")
    except OSError as exc:
        raise PromptRenderError(f"{template_name}: missing fragment {include_path!r}") from exc
    for line in text.splitlines():
        if _INCLUDE_RE.match(line):
            raise PromptRenderError(
                f"{template_name}: nested include not allowed in fragment {include_path!r}"
            )
    return text


def render_template(name: str) -> str:
    """Render one `prompts/_src/{name}.md` template to its prompt text."""
    template_name = f"{name}.md"
    template_path = SRC_DIR / template_name
    lines = template_path.read_text(encoding="utf-8").splitlines(keepends=True)
    rendered: list[str] = []
    for line in lines:
        include_match = _INCLUDE_RE.match(line.removesuffix("\r\n").removesuffix("\n"))
        if include_match is None:
            rendered.append(line)
            continue
        rendered.append(_read_fragment(include_match.group(1), template_name))
    return "".join(rendered)


def render_all() -> dict[str, str]:
    """Render every generated specialist prompt keyed by file stem."""
    return {name: render_template(name) for name in TEMPLATE_NAMES}


def drifted_prompts() -> list[str]:
    """Return names whose on-disk generated prompt differs from rendering."""
    drift: list[str] = []
    for name, rendered in render_all().items():
        target = PROMPTS_DIR / f"{name}.md"
        try:
            current = target.read_text(encoding="utf-8")
        except OSError:
            drift.append(name)
            continue
        if current != rendered:
            drift.append(name)
    return drift


def write_prompts() -> list[str]:
    """Write every generated prompt; return the names written."""
    written: list[str] = []
    for name, rendered in render_all().items():
        target = PROMPTS_DIR / f"{name}.md"
        target.write_text(rendered, encoding="utf-8")
        written.append(name)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail if generated prompts on disk differ from prompts/_src",
    )
    args = parser.parse_args(argv)
    if args.check:
        drift = drifted_prompts()
        if drift:
            for name in drift:
                print(
                    f"prompt drift: prompts/{name}.md differs from prompts/_src; "
                    "run `python tools/render_prompts.py`",
                    file=sys.stderr,
                )
            return 1
        return 0
    for name in write_prompts():
        print(f"rendered prompts/{name}.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
