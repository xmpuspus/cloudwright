"""The review command shows the text of a design as written, and each framework that it does not check."""

import json

import pytest
from cloudwright.critique import CritiqueReport
from cloudwright.spec import ArchSpec, Component, ComponentCost, Constraints, CostEstimate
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
    assert ("passes every critic" in _review(tmp_path)) is (not not_covered)


def test_a_saved_guess_does_not_meet_a_budget(tmp_path):
    part = Component(id="job", service="custom_batch", provider="aws", label="Job")
    guess = CostEstimate(
        monthly_total=10, breakdown=[ComponentCost(component_id="job", service="custom_batch", monthly=10)]
    )
    spec = ArchSpec(name="Jobs", components=[part], cost_estimate=guess, constraints=Constraints(budget_monthly=100))
    design, rules = tmp_path / "jobs.yaml", tmp_path / "rules.yaml"
    design.write_text(spec.to_yaml())
    rules.write_text("rules:\n  - {name: budget, check: budget_monthly, value: 100, severity: deny}\n")
    result = CliRunner().invoke(app, ["policy", str(design), "--rules", str(rules)], env={"COLUMNS": "200"})
    assert result.exit_code == 1, result.output
    scored = CliRunner().invoke(app, ["score", str(design), "--with-cost"], env={"COLUMNS": "200"})
    assert scored.exit_code == 0 and "Under budget" not in scored.output


@pytest.mark.parametrize(("zones", "shown"), [("REGIONAL", "multi-AZ enabled"), ("ZONAL", "single-AZ (risk)")])
def test_a_compliance_report_reads_the_zones_of_cloud_sql(zones, shown):
    from cloudwright.exporter.compliance_report import render
    from cloudwright.validator import Validator

    database = Component(
        id="db",
        service="cloud_sql",
        provider="gcp",
        label="DB",
        config={"availability_type": zones, "encryption": True},
    )
    spec = ArchSpec(name="Orders", provider="gcp", region="europe-west1", components=[database])
    [result] = Validator().validate(spec, compliance=["soc2"])
    assert shown in render(spec, result)
