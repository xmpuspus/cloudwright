from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cloudwright.cost import CostEngine
from cloudwright.spec import ArchSpec

FIXTURES = Path(__file__).resolve().parents[3] / "examples/change-review"


def _run(directory, *args):
    env = dict(os.environ, NO_COLOR="1", COLUMNS="140", PYTHON_DOTENV_DISABLED="1")
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLOUDWRIGHT_LLM_PROVIDER"):
        env.pop(key, None)
    result = subprocess.run(
        [sys.executable, "-m", "cloudwright_cli", *map(str, args)],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_offline_template_has_matching_machine_and_human_requirements(tmp_path):
    args = (
        "design",
        "AWS three-tier 3-tier web app with RDS and ALB",
        "--budget",
        "500",
        "--availability",
        "99.99",
        "--compliance",
        "soc2",
    )
    data = json.loads(_run(tmp_path, "--json", *args))["data"]
    requirements = {item["name"]: item for item in data["requirements"]}
    estimate = data["spec"]["cost_estimate"]
    assert data["spec"]["metadata"]["template_name"]
    assert requirements["budget"]["status"] == "violated"
    assert requirements["budget"]["overrun"] == pytest.approx(estimate["monthly_total"] - 500)
    assert requirements["availability"]["status"] == "unknown"
    assert requirements["region"]["status"] == "met"
    assert requirements["policy"]["status"] == "violated"

    output = tmp_path / "offline-template.yaml"
    human = _run(tmp_path, *args, "--output", output)
    assert "Design Requirements" in human and "Budget" in human and "violated" in human
    assert "Availability" in human and "unknown" in human
    assert f"{requirements['budget']['overrun']:.2f}" in human
    assert "Pricing confidence" in human
    assert ArchSpec.from_file(output).metadata["requirements"] == data["requirements"]


def test_saved_quote_is_repriced_for_the_requested_tier_and_workload(tmp_path):
    file = FIXTURES / "head-saved.yaml"
    spec = ArchSpec.from_file(file)
    reference = CostEngine().estimate(spec, pricing_tier="reserved_1yr", workload_profile="large", require_known=True)
    result = json.loads(
        _run(
            tmp_path,
            "--json",
            "cost",
            file,
            "--pricing-tier",
            "reserved_1yr",
            "--workload-profile",
            "large",
        )
    )["data"]["estimate"]
    assert result["monthly_total"] != spec.cost_estimate.monthly_total
    assert result == reference.model_dump(exclude_none=True)
