"""Tests for the SVG/PNG rendering pipeline."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from cloudwright.exporter.renderer import D2Error, DiagramRenderer
from cloudwright.spec import ArchSpec, Component, Connection


def _sample_spec() -> ArchSpec:
    return ArchSpec(
        name="Test",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2),
            Component(id="db", service="rds", provider="aws", label="DB", tier=3),
        ],
        connections=[Connection(source="web", target="db")],
    )


def test_d2_available_check():
    result = DiagramRenderer.is_available()
    assert isinstance(result, bool)


def test_graceful_degradation_without_d2(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    renderer = DiagramRenderer()
    result = renderer.render_svg(_sample_spec())
    assert isinstance(result, str)
    # Should contain D2 source text as fallback
    assert "theme-id" in result or "D2" in result


def test_fallback_contains_install_hint(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    renderer = DiagramRenderer()
    result = renderer.render_svg(_sample_spec())
    assert "D2 binary not installed" in result or "d2lang.com" in result


@pytest.mark.parametrize("render", [DiagramRenderer.render_svg, DiagramRenderer.render_svg_fallback])
def test_a_tool_error_cannot_close_the_comment(monkeypatch, render):
    error = "bad label ---><svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script>--!>"
    monkeypatch.setattr("shutil.which", lambda tool: f"/fake/{tool}")
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", error))

    comment = render(DiagramRenderer(), _sample_spec()).splitlines()[0]
    assert "render error: bad label" in comment
    assert comment.startswith("<!-- ") and comment.endswith(" -->")
    assert "--" not in comment[4:-3]


def test_render_png_raises_without_d2(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    renderer = DiagramRenderer()
    with pytest.raises(RuntimeError, match="D2 binary not installed"):
        renderer.render_png(_sample_spec())


@pytest.mark.skipif(not DiagramRenderer.is_available(), reason="D2 binary not installed")
def test_render_svg_produces_valid_svg():
    renderer = DiagramRenderer()
    svg = renderer.render_svg(_sample_spec())
    assert "<svg" in svg or "svg" in svg.lower()


@pytest.mark.skipif(not DiagramRenderer.is_available(), reason="D2 binary not installed")
@pytest.mark.slow
def test_render_png_produces_bytes():
    # D2 PNG rendering downloads Chromium on first run — can take several minutes
    renderer = DiagramRenderer()
    data = renderer.render_png(_sample_spec())
    assert isinstance(data, bytes)
    assert len(data) > 0


@pytest.mark.skipif(not DiagramRenderer.is_available(), reason="D2 binary not installed")
@pytest.mark.slow
def test_render_png_is_png_magic_bytes():
    renderer = DiagramRenderer()
    data = renderer.render_png(_sample_spec())
    # PNG magic bytes: \x89PNG
    assert data[:4] == b"\x89PNG"


def test_render_svg_fallback_without_mmdc(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    renderer = DiagramRenderer()
    result = renderer.render_svg_fallback(_sample_spec())
    assert isinstance(result, str)
    # Should contain mermaid source as fallback
    assert "flowchart" in result.lower() or "graph" in result.lower() or "mmdc" in result


def test_svg_in_formats():
    from cloudwright.exporter import FORMATS

    assert "svg" in FORMATS


def test_png_in_formats():
    from cloudwright.exporter import FORMATS

    assert "png" in FORMATS


def test_c4_in_formats():
    from cloudwright.exporter import FORMATS

    assert "c4" in FORMATS


def test_export_spec_svg_without_d2(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)
    from cloudwright.exporter import export_spec

    content = export_spec(_sample_spec(), "svg")
    assert isinstance(content, str)
    # Fallback should include D2 source
    assert "->" in content


def test_export_spec_c4_dispatches():
    from cloudwright.exporter import export_spec

    content = export_spec(_sample_spec(), "c4")
    assert isinstance(content, str)
    # C4 L2 container diagram output
    assert "Test" in content
    assert "Container" in content or "c4" in content.lower() or "->" in content


class _StubD2:
    """Stands in for ``subprocess.run``. A run fails or times out as told, else it writes the output file."""

    def __init__(self, *outcomes):
        self.outcomes, self.sources = list(outcomes), []

    def __call__(self, command, **kwargs):
        self.sources.append(Path(command[-2]).read_text())
        outcome = self.outcomes.pop(0)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if outcome != "ok":
            return subprocess.CompletedProcess(command, 1, "", outcome)
        Path(command[-1]).write_text("<svg>drawn</svg>")
        return subprocess.CompletedProcess(command, 0, "", "")


def _stub_d2(monkeypatch, *outcomes):
    stub = _StubD2(*outcomes)
    monkeypatch.setattr("shutil.which", lambda tool: f"/fake/{tool}")
    monkeypatch.setattr("subprocess.run", stub)
    return stub


@pytest.mark.parametrize("first", ["icon site answered 403", "timeout"])
def test_render_svg_tries_again_without_icons(monkeypatch, first):
    stub = _stub_d2(monkeypatch, first, "ok")

    assert DiagramRenderer().render_svg(_sample_spec()) == "<svg>drawn</svg>"
    assert ["icon:" in source for source in stub.sources] == [True, False]


def test_render_svg_reports_the_second_error(monkeypatch):
    stub = _stub_d2(monkeypatch, "icon site answered 403", "still broken")

    comment, source = DiagramRenderer().render_svg(_sample_spec()).split("\n", 1)
    assert comment.startswith("<!-- D2 render error: ") and "still broken" in comment
    assert "403" not in comment
    assert source == stub.sources[0]


def test_render_svg_strict_raises_when_d2_fails(monkeypatch):
    _stub_d2(monkeypatch, "first", "second")

    with pytest.raises(D2Error, match="D2 render failed: second"):
        DiagramRenderer().render_svg(_sample_spec(), strict=True)


def test_render_svg_strict_raises_without_d2(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda x: None)

    with pytest.raises(D2Error, match="D2 binary not installed"):
        DiagramRenderer().render_svg(_sample_spec(), strict=True)


@pytest.mark.parametrize("outcome", ["bad source", "timeout"])
def test_render_png_raises_a_d2_error(monkeypatch, outcome):
    _stub_d2(monkeypatch, outcome)

    with pytest.raises(D2Error, match="D2 render failed: "):
        DiagramRenderer().render_png(_sample_spec())


@pytest.mark.parametrize(
    ("first", "second"),
    [("timeout", "timeout"), ("timeout", "still broken"), ("icon site answered 403", "timeout")],
)
def test_render_svg_raises_when_a_run_times_out(monkeypatch, first, second):
    _stub_d2(monkeypatch, first, second)

    with pytest.raises(D2Error, match="timed out after 30"):
        DiagramRenderer().render_svg(_sample_spec())


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ({"side_effect": PermissionError("d2 cannot run")}, "d2 cannot run"),
        ({"return_value": subprocess.CompletedProcess([], 0, "", "")}, "failed: No such file or directory$"),
    ],
)
def test_d2_without_a_start_or_an_output_file_is_a_d2_error(monkeypatch, outcome, message):
    monkeypatch.setattr("shutil.which", lambda tool: f"/fake/{tool}")
    monkeypatch.setattr("subprocess.run", Mock(**outcome))

    with pytest.raises(D2Error, match=message):
        DiagramRenderer().render_png(_sample_spec())


def test_render_png_draws_without_icons(monkeypatch):
    sources = []
    monkeypatch.setattr("shutil.which", lambda tool: f"/fake/{tool}")
    monkeypatch.setattr(
        "cloudwright.exporter.renderer._run_d2", lambda source, *args, **kwargs: sources.append(source) or b"png"
    )

    assert DiagramRenderer().render_png(_sample_spec()) == b"png"
    assert "icon:" not in sources[0]

    monkeypatch.setattr("shutil.which", lambda tool: None)
    with pytest.raises(D2Error, match="D2 binary not installed"):
        DiagramRenderer().render_png(_sample_spec())
