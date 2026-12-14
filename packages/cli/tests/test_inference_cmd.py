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


def test_prepared_workload_sweeps_via_cli_subprocess(tmp_path):
    import os
    import subprocess
    import sys
    from copy import deepcopy
    from pathlib import Path

    repository = Path(__file__).resolve().parents[3]
    fixtures = repository / "packages/core/tests/fixtures/inference"
    cases = json.loads((fixtures / "ai.json").read_text(), parse_float=Decimal)
    env = dict(os.environ, PYTHON_DOTENV_DISABLED="1")
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLOUDWRIGHT_LLM_PROVIDER"):
        env.pop(name, None)

    for key, filename in (("arithmetic", "synthetic"), ("public_scenario", "h200-reference")):
        baseline = json.loads((repository / "examples/inference" / f"{filename}.json").read_text())
        scenario = cases[key]
        successes = scenario.get("successes_per_month")
        flags = []
        if successes is None:
            successes = [rate * 3600 * scenario["hours"] for rate in scenario["steady_successes_per_second"]]
            flags = [
                "--mlperf-result",
                str(fixtures / scenario["benchmark_file"]),
                "--measurement-source",
                "MLPerf v6.1 H200 Llama 3.1-8B Server",
                "--max-in-flight",
                "500",
            ]
        for index, count in enumerate(successes):
            comparison = deepcopy(baseline)
            comparison["workload"]["successes"] = count
            if key == "arithmetic":
                for option in (comparison["hosted"], comparison["gpu"]["operating_point"]):
                    option["latency"]["p99_ms"] = scenario["synthetic_p99_ms"][index]
            path = tmp_path / f"{filename}-{count}.json"
            path.write_text(json.dumps(comparison))
            result = subprocess.run(
                [sys.executable, "-m", "cloudwright_cli", "--json", "inference-cost", str(path), *flags],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            report = json.loads(result.stdout)["data"]["inference"]
            assert Decimal(report["hosted_total"]) == scenario["monthly_usd_hosted"][index]
            assert Decimal(report["gpu_total"]) == scenario["monthly_usd_gpu"]
            if key == "arithmetic":
                assert Decimal(report["feasible_crossing_successes"]) == 100_000
                assert Decimal(report["hosted_cost_per_1000_successes"]) == Decimal("4.20")
            else:
                assert report["feasible_crossing_successes"] is None
                assert report["hosted_feasibility"]["status"] == "unknown"
                assert report["crossing_feasibility"]["status"] == "over_limit"
                assert round(Decimal(report["theoretical_crossing_successes_per_second"]), 2) == Decimal("95.67")
                observed = report["inputs"]["gpu"]["operating_point"]
                assert observed["completed_requests"] == 40104
                assert observed["latency"] != observed["raw_latency"]
