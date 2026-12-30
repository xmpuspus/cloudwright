from __future__ import annotations

import json
from pathlib import Path

from cloudwright_cli.main import app
from typer.testing import CliRunner

FIXTURES = Path(__file__).resolve().parents[3] / "examples/finops-reconciliation"


def test_reconciliation_cli_machine_and_terminal_output():
    manifest = FIXTURES / "aws-mapping.json"
    source = FIXTURES / "aws-four.csv"
    args = ["reconcile-cost", str(manifest), "--actual", str(source)]
    runner = CliRunner()
    result = runner.invoke(app, ["--json", *args])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["data"]
    assert report["total"]["billed"] == "2.63430000000"
    assert report["unmatched"]["billed"] == "-0.98970000000"
    assert report["unmatched"]["forecast"] == "1.25"

    human = runner.invoke(app, args, env={"COLUMNS": "120"})
    assert human.exit_code == 0, human.output
    assert "Coverage partial" in human.stdout
    assert "Unmapped billed spend" in human.stdout
    assert "-0.98970000000" in human.stdout
    assert "1234567890123" not in human.stdout


def test_reconciliation_cli_does_not_disclose_duplicate_resource_inputs():
    manifest = FIXTURES / "aws-mapping.json"
    source = FIXTURES / "aws-four.csv"
    result = CliRunner().invoke(
        app, ["--json", "reconcile-cost", str(manifest), "--actual", str(source), "--actual", str(source)]
    )
    assert result.exit_code != 0
    assert "Duplicate actual rows" in json.loads(result.stdout)["error"]["message"]
    assert "i-021f2ebl49063f9l1" not in result.stdout
