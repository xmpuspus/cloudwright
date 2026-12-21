"""Tests for the drift CLI command."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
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


@pytest.mark.parametrize("preview_status", ["blocked", "passed", None])
def test_remediation_status_matches_the_requested_operation(tmp_path, monkeypatch, preview_status):
    from cloudwright import drift, planner
    from cloudwright.planner import PlanResult, PlanStep
    from cloudwright.spec import ArchSpec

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
