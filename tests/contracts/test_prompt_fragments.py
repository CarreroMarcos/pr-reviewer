"""Generated specialist prompts must match their `prompts/_src` fragments.

The three specialist prompts are rendered from `prompts/_src/*.md`
templates plus shared `prompts/_src/specialist_common/*.md` fragments by
`tools/render_prompts.py`. This contract regenerates them in memory and
asserts the committed prompts are byte-identical, and that no `_src`
source file leaks into the runtime fan-out prompt manifest (the Lambda
zip packages only flat `prompts/*.md`).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from worker_handler import _FANOUT_PROMPT_FILES

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PROMPTS_DIR = REPO_ROOT / "prompts"
RENDER_SCRIPT = REPO_ROOT / "tools" / "render_prompts.py"


def _load_render_module():
    spec = importlib.util.spec_from_file_location("render_prompts", RENDER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_prompts = _load_render_module()


def test_specialist_prompts_match_rendered_fragments():
    for name in render_prompts.TEMPLATE_NAMES:
        expected = render_prompts.render_template(name)
        on_disk = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        assert on_disk == expected, (
            f"prompts/{name}.md drifted from prompts/_src — run `python tools/render_prompts.py`"
        )


def test_renderer_check_reports_no_drift():
    assert render_prompts.drifted_prompts() == []


def test_no_src_fragments_in_fanout_prompt_manifest():
    assert _FANOUT_PROMPT_FILES, "prompt manifest unexpectedly empty"
    for key, filename in _FANOUT_PROMPT_FILES.items():
        assert "_src" not in filename, f"{key}: fragment source in prompt manifest"
        assert Path(filename).name == filename, f"{key}: manifest filename {filename!r} is not flat"
        assert filename.endswith(".md"), f"{key}: manifest filename is not markdown"
    specialist_files = {_FANOUT_PROMPT_FILES[key] for key in ("correctness", "security", "tests")}
    assert specialist_files == {f"{name}.md" for name in render_prompts.TEMPLATE_NAMES}


def test_renderer_is_single_pass_line_replacement(tmp_path, monkeypatch):
    src = tmp_path / "_src"
    out = tmp_path / "prompts"
    common = src / "specialist_common"
    common.mkdir(parents=True)
    out.mkdir()
    (common / "frag.md").write_text("shared {{DIFF}}\n", encoding="utf-8")
    (src / "specialist_correctness.md").write_text(
        "before\n<!-- include: specialist_common/frag.md -->\nafter\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    monkeypatch.setattr(render_prompts, "PROMPTS_DIR", out)
    assert render_prompts.render_template("specialist_correctness") == (
        "before\nshared {{DIFF}}\nafter\n"
    )


def test_renderer_rejects_missing_or_nested_fragments(tmp_path, monkeypatch):
    src = tmp_path / "_src"
    (src / "specialist_common").mkdir(parents=True)
    (src / "specialist_common" / "nested.md").write_text(
        "<!-- include: specialist_common/x.md -->\n", encoding="utf-8"
    )
    (src / "specialist_correctness.md").write_text(
        "<!-- include: specialist_common/nested.md -->\n", encoding="utf-8"
    )
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    with pytest.raises(render_prompts.PromptRenderError, match="nested include"):
        render_prompts.render_template("specialist_correctness")
    (src / "specialist_correctness.md").write_text(
        "<!-- include: specialist_common/missing.md -->\n", encoding="utf-8"
    )
    with pytest.raises(render_prompts.PromptRenderError, match="missing fragment"):
        render_prompts.render_template("specialist_correctness")


def test_renderer_rejects_include_path_escaping_src(tmp_path, monkeypatch):
    src = tmp_path / "_src"
    src.mkdir()
    (tmp_path / "outside.md").write_text("secret outside\n", encoding="utf-8")
    (src / "specialist_correctness.md").write_text(
        "<!-- include: ../outside.md -->\n", encoding="utf-8"
    )
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    with pytest.raises(render_prompts.PromptRenderError, match="escapes prompts/_src"):
        render_prompts.render_template("specialist_correctness")
    # Deeper traversal out of `_src` is rejected the same way.
    (src / "specialist_correctness.md").write_text(
        "<!-- include: specialist_common/../../outside.md -->\n", encoding="utf-8"
    )
    with pytest.raises(render_prompts.PromptRenderError, match="escapes prompts/_src"):
        render_prompts.render_template("specialist_correctness")


def test_renderer_check_detects_drift_and_exit_codes(tmp_path, monkeypatch, capsys):
    src = tmp_path / "_src"
    out = tmp_path / "prompts"
    src.mkdir()
    out.mkdir()
    for name in render_prompts.TEMPLATE_NAMES:
        (src / f"{name}.md").write_text(f"{name} v1\n", encoding="utf-8")
    (out / "specialist_correctness.md").write_text(
        "specialist_correctness stale\n", encoding="utf-8"
    )
    (out / "specialist_security.md").write_text("specialist_security v1\n", encoding="utf-8")
    (out / "specialist_tests.md").write_text("specialist_tests v1\n", encoding="utf-8")
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    monkeypatch.setattr(render_prompts, "PROMPTS_DIR", out)
    assert render_prompts.drifted_prompts() == ["specialist_correctness"]
    assert render_prompts.main(["--check"]) == 1
    captured = capsys.readouterr()
    assert "prompt drift: prompts/specialist_correctness.md" in captured.err
    # Once the drifted prompt matches its rendering, --check succeeds.
    (out / "specialist_correctness.md").write_text("specialist_correctness v1\n", encoding="utf-8")
    assert render_prompts.drifted_prompts() == []
    assert render_prompts.main(["--check"]) == 0


def test_renderer_write_prompts_writes_exact_rendered_content(tmp_path, monkeypatch):
    src = tmp_path / "_src"
    out = tmp_path / "prompts"
    common = src / "specialist_common"
    common.mkdir(parents=True)
    out.mkdir()
    (common / "shared.md").write_text("shared body\n", encoding="utf-8")
    for name in render_prompts.TEMPLATE_NAMES:
        body = f"head\n<!-- include: specialist_common/shared.md -->\n{name} tail\n"
        (src / f"{name}.md").write_text(body, encoding="utf-8")
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    monkeypatch.setattr(render_prompts, "PROMPTS_DIR", out)
    for name in render_prompts.TEMPLATE_NAMES:
        assert not (out / f"{name}.md").exists()
    assert render_prompts.main([]) == 0
    for name in render_prompts.TEMPLATE_NAMES:
        target = out / f"{name}.md"
        assert target.is_file()
        assert (
            target.read_text(encoding="utf-8")
            == render_prompts.render_template(name)
            == (f"head\nshared body\n{name} tail\n")
        )


def test_renderer_drift_treats_absent_target_as_drift(tmp_path, monkeypatch):
    src = tmp_path / "_src"
    out = tmp_path / "prompts"
    src.mkdir()
    out.mkdir()
    for name in render_prompts.TEMPLATE_NAMES:
        (src / f"{name}.md").write_text(f"{name} v1\n", encoding="utf-8")
    (out / "specialist_correctness.md").write_text("specialist_correctness v1\n", encoding="utf-8")
    (out / "specialist_security.md").write_text("specialist_security v1\n", encoding="utf-8")
    monkeypatch.setattr(render_prompts, "SRC_DIR", src)
    monkeypatch.setattr(render_prompts, "PROMPTS_DIR", out)
    assert not (out / "specialist_tests.md").exists()
    assert render_prompts.drifted_prompts() == ["specialist_tests"]
    assert render_prompts.main(["--check"]) == 1
