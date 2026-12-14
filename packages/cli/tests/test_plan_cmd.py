from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from cloudwright import ArchSpec


@pytest.mark.parametrize("validate_only", [False, True])
def test_plan_reports_requested_outcome_in_json_and_exit_code(tmp_path, validate_only):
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
        '  plan) printf "Error: No value for required variable\\n" >&2; exit 1 ;;\n'
        "  *) exit 81 ;;\n"
        "esac\n"
    )
    binary.chmod(0o755)
    calls = tmp_path / "calls"
    flags = ["--no-plan"] if validate_only else []
    env = {
        "PATH": os.defpath,
        "CLOUDWRIGHT_TF_BINARY": str(binary),
        "PLAN_TEST_CALLS": str(calls),
        "NO_COLOR": "1",
    }
    command = [sys.executable, "-m", "cloudwright_cli", "--json", "plan", str(spec_path), *flags]
    completed = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == (0 if validate_only else 1), completed.stderr
    result = json.loads(completed.stdout)["data"]
    assert result["validated"] and not result["plan_ran"]
    assert result["ok"] == validate_only
    assert result["validation"]["status"] == "passed"
    assert result["preview"]["status"] == ("skipped" if validate_only else "blocked")
    assert result["preview"]["reason"] == ("validate_only" if validate_only else "missing_variables")
    assert calls.read_text().splitlines() == ["init", "validate"] + ([] if validate_only else ["plan"])
    assert "\x1b" not in completed.stdout
