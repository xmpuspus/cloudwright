import json
from decimal import Decimal

from cloudwright_cli.main import app
from typer.testing import CliRunner


def test_inference_cost_cli_offline(tmp_path):
    workload = {
        "workload": {
            "successes": 50_000,
            "period_hours": 700,
            "input_tokens_per_attempt": 1000,
            "output_tokens_per_attempt": 1000,
            "cached_input_fraction": "0.5",
            "attempts_per_success": "1.2",
        },
        "hosted": {
            "source": "Synthetic hosted rates",
            "as_of": "2026-12-14",
            "currency": "USD",
            "input_per_million": 1,
            "output_per_million": 3,
            "cached_input_per_million": 0,
        },
        "gpu": {
            "source": "Synthetic GPU rates",
            "as_of": "2026-12-14",
            "currency": "USD",
            "hourly_rate_per_replica": "0.6",
            "billed_hours": 700,
            "replicas": 1,
        },
    }
    path = tmp_path / "load.json"
    path.write_text(json.dumps(workload))
    runner = CliRunner()
    result = runner.invoke(app, ["--json", "inference-cost", str(path)])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["data"]["inference"]
    assert Decimal(report["hosted_total"]) == 210
    assert Decimal(report["gpu_total"]) == 420
    assert report["gpu_feasibility"]["status"] == "unknown"
    assert report["feasible_crossing_successes"] is None

    result = runner.invoke(app, ["inference-cost", str(path)])
    assert result.exit_code == 0, result.output
    assert "Feasible crossing: unavailable" in result.stdout

    path.write_text("null")
    result = runner.invoke(app, ["--json", "inference-cost", str(path)])
    assert result.exit_code != 0
    assert "Expected a JSON object" in result.stdout
