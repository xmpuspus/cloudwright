"""The review command shows the text of a design as written, and each framework that it does not check."""

import json

import pytest
from cloudwright.critique import CritiqueReport
from cloudwright.spec import ArchSpec, Component
from cloudwright_cli.main import app
from typer.testing import CliRunner


def _review(tmp_path, *args, switches=()):
    web = Component(id="web", service="ec2", provider="aws", label="Web [/x]")
    path = tmp_path / "design.yaml"
    path.write_text(ArchSpec(name="Orders [/y]", components=[web]).to_yaml())
    result = CliRunner().invoke(app, [*switches, "review", str(path), *args], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.output


def test_review_shows_brackets_and_the_unchecked_framework(tmp_path):
    shown = _review(tmp_path, "--compliance", "iso [27001],soc2")
    assert "Orders [/y]" in shown
    assert 'Cloudwright does not check "iso [27001]"' in shown
    data = json.loads(_review(tmp_path, "--compliance", "iso27001", switches=["--json"]))["data"]["review"]
    assert data["not_covered"] == ["ISO27001"]


@pytest.mark.parametrize("not_covered", [[], ["iso27001"]])
def test_review_says_that_a_design_passes_only_if_every_framework_was_checked(tmp_path, monkeypatch, not_covered):
    report = CritiqueReport(100, "A", not_covered=not_covered)
    monkeypatch.setattr("cloudwright.critique.critique", lambda *args, **kwargs: report)
    assert ("passes every critic" in _review(tmp_path)) is not not_covered
