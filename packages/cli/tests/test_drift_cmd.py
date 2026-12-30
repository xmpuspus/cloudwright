"""Tests for the drift CLI command."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloudwright.spec import ArchSpec, Component
from cloudwright_cli.main import app
from typer.testing import CliRunner

runner = CliRunner()


def test_drift_missing_spec(tmp_path: Path):
    result = runner.invoke(app, ["drift", str(tmp_path / "nonexistent.yaml"), str(tmp_path / "state.tfstate")])
    assert result.exit_code != 0


def test_drift_missing_infra(tmp_path: Path):
    spec = tmp_path / "spec.yaml"
    spec.write_text("name: test\n")
    result = runner.invoke(app, ["drift", str(spec), str(tmp_path / "nonexistent.tfstate")])
    assert result.exit_code != 0


def test_drift_help():
    result = runner.invoke(app, ["drift", "--help"])
    assert result.exit_code == 0
    assert "drift" in result.output.lower() or "infrastructure" in result.output.lower()


def test_inventory_drift_shows_partial_coverage_and_zero_values(tmp_path):
    fixture = Path(__file__).parents[2] / "core/tests/fixtures/dated-inventory.json"
    inventory = json.loads(fixture.read_text())
    design = ArchSpec(
        name="Approved architecture",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id=row["id"],
                service=row["service"],
                provider="aws",
                label=row["id"],
                config={key: value for key, value in row.items() if key not in {"id", "service"}},
            )
            for row in inventory["approved"]
        ],
    )
    path = tmp_path / "approved.yaml"
    path.write_text(design.to_yaml())
    result = runner.invoke(
        app,
        [
            "--json",
            "drift",
            str(path),
            str(fixture),
            "--format",
            "inventory",
            "--observed-at",
            inventory["snapshots"][1]["at"],
            "--remediate",
        ],
    )
    assert result.exit_code == 0, result.output
    comparison = json.loads(result.stdout)["data"]
    assert comparison["drift"]["coverage"] == "partial"
    assert not comparison["drift"]["complete"]
    rows = {resource["identity"]: resource for resource in comparison["drift"]["resources"]}
    assert rows["frontend-01"]["attributes"][0]["observed"] == 0
    assert rows["db-01"]["attributes"][0]["observed"] is False
    assert comparison["remediation"]["mode"] == "preview"


@pytest.mark.parametrize("preview_status", ["blocked", "passed", None])
def test_remediation_status_matches_the_requested_operation(tmp_path, monkeypatch, preview_status):
    from cloudwright import drift, planner
    from cloudwright.planner import PlanResult, PlanStep

    desired = ArchSpec(name="Desired architecture", provider="aws", region="us-east-1")
    report = SimpleNamespace(deployed_spec=desired, design_spec=desired)
    monkeypatch.setattr(drift, "detect_drift", lambda *_args, **_kwargs: report)

    def plan_terraform(spec, *, run_plan):
        assert spec is desired
        assert run_plan == (preview_status is not None)
        passed = preview_status == "passed"
        return PlanResult(
            tool="terraform",
            available=True,
            validated=True,
            plan_ran=passed,
            ok=not run_plan or passed,
            validation=PlanStep("passed", "Validation passed."),
            preview=PlanStep(preview_status or "skipped", "Fixture preview outcome."),
        )

    monkeypatch.setattr(planner, "plan_terraform", plan_terraform)
    spec = tmp_path / "spec.yaml"
    infra = tmp_path / "state.tfstate"
    spec.touch()
    infra.touch()
    args = ["drift", str(spec), str(infra), "--remediate"]
    if preview_status is not None:
        args.append("--run-plan")
    completed = runner.invoke(app, args)

    assert completed.exit_code == 0, completed.output
    label = "valid" if preview_status is None else f"preview {preview_status}"
    assert f"Plan: {label}." in completed.output
    assert f"Plan (terraform): {label}" in completed.output
