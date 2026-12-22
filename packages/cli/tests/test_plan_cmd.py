from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cloudwright import ArchSpec


@pytest.mark.parametrize("columns", ["80", "160"])
def test_plan_help_explains_validation_and_preview_limits(columns):
    from click import unstyle
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, ["plan", "--help"], env={"COLUMNS": columns, "NO_COLOR": "1"})
    assert result.exit_code == 0, result.output
    help_text = " ".join(unstyle(result.output).replace("│", " ").split())
    assert "Validate or preview exported infrastructure" in help_text
    assert "Initialization can download dependencies" in help_text
    assert "provider APIs and require credentials" in help_text
    assert "Nothing is applied" in help_text
    assert "without requesting a plan" in help_text


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("validate_only", [False, True])
def test_plan_reports_requested_outcome_and_exit_code(tmp_path, validate_only, json_output):
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(
        ArchSpec.model_validate(
            {
                "name": "Preview",
                "provider": "aws",
                "region": "us-east-1",
                "components": [{"id": "store", "service": "s3", "provider": "aws", "label": "Store", "tier": 4}],
            }
        ).to_yaml()
    )
    binary = tmp_path / "fake-terraform"
    binary.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$1" >> "$PLAN_TEST_CALLS"\n'
        'case "$1" in\n'
        "  init|validate) exit 0 ;;\n"
        '  plan) printf "Error: No value for required variable [bold]details[/bold]\\n" >&2; exit 1 ;;\n'
        "  *) exit 81 ;;\n"
        "esac\n"
    )
    binary.chmod(0o755)
    calls = tmp_path / "calls"
    flags = ["--no-plan"] if validate_only else []
    repository = Path(__file__).resolve().parents[3]
    env = {
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(str(repository / "packages" / package) for package in ("core", "cli")),
        "PYTHON_DOTENV_DISABLED": "1",
        "CLOUDWRIGHT_TF_BINARY": str(binary),
        "PLAN_TEST_CALLS": str(calls),
        "NO_COLOR": "1",
    }
    format_flags = ["--json"] if json_output else []
    command = [sys.executable, "-m", "cloudwright_cli", *format_flags, "plan", str(spec_path), *flags]
    completed = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == (0 if validate_only else 1), completed.stderr
    if json_output:
        result = json.loads(completed.stdout)["data"]
        assert result["validated"] and not result["plan_ran"]
        assert result["ok"] == validate_only
        assert result["validation"]["status"] == "passed"
        assert result["preview"]["status"] == ("skipped" if validate_only else "blocked")
        assert result["preview"]["reason"] == ("validate_only" if validate_only else "missing_variables")
    else:
        assert "Initialization passed" in completed.stdout
        assert "Validation passed" in completed.stdout
        assert (
            "Preview skipped (validate_only):" if validate_only else "Preview blocked (missing_variables):"
        ) in completed.stdout
        assert "DEPLOYABLE" not in completed.stdout
        if not validate_only:
            assert "No value for required variable [bold]details[/bold]" in completed.stdout
    assert calls.read_text().splitlines() == ["init", "validate"] + ([] if validate_only else ["plan"])
    assert "\x1b" not in completed.stdout
