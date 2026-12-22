"""The cost and compare commands price the current design and report what they cannot price."""

from __future__ import annotations

import csv
import json
from io import StringIO

import pytest
from cloudwright.cost import CostEngine
from cloudwright.spec import ArchSpec, Component, Connection, CostEstimate
from cloudwright_cli.main import app
from typer.testing import CliRunner


def _spec(**changes) -> ArchSpec:
    spec = ArchSpec(
        name="Two VMs",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", config={"instance_type": "m5.large"}),
            Component(id="api", service="ec2", provider="aws", label="API", config={"instance_type": "m5.large"}),
        ],
        connections=[Connection(source="web", target="api", estimated_monthly_gb=0)],
    )
    return spec.model_copy(update=changes)


def _cost(tmp_path, spec, *args, switches=(), command="cost"):
    path = tmp_path / "spec.yaml"
    path.write_text(spec.to_yaml())
    result = CliRunner().invoke(app, [*switches, command, str(path), *args], env={"COLUMNS": "160"})
    assert result.exit_code == 0, result.output
    return result.output


def test_cost_reprices_a_saved_quote_unless_saved_is_requested(tmp_path):
    spec = _spec(cost_estimate=CostEstimate(monthly_total=1000, pricing_tier="reserved_1yr"))
    reference = CostEngine().estimate(spec, require_known=True)

    current = json.loads(_cost(tmp_path, spec, switches=["--json"]))["data"]
    saved = json.loads(_cost(tmp_path, spec, "--saved", switches=["--json"]))["data"]

    assert current["source"] == "current" and current["estimate"]["monthly_total"] == reference.monthly_total
    assert saved["source"] == "saved" and saved["estimate"]["monthly_total"] == 1000


def test_saved_focus_uses_the_tier_recorded_on_the_quote(tmp_path):
    spec = CostEngine().price(_spec(), pricing_tier="reserved_1yr")

    rows = list(csv.DictReader(StringIO(_cost(tmp_path, spec, "--saved", "--focus"))))

    assert rows and {row["PricingCategory"] for row in rows} == {"Committed"}


@pytest.mark.parametrize("flags", [("--pricing-tier", "spot"), ("--compare", "gcp")])
def test_saved_quotes_are_not_repriced(tmp_path, flags):
    path = tmp_path / "spec.yaml"
    path.write_text(CostEngine().price(_spec()).to_yaml())

    result = CliRunner().invoke(app, ["cost", str(path), "--saved", *flags])

    assert result.exit_code != 0


def test_cost_reports_an_unpriced_component_as_an_unknown_total(tmp_path):
    spec = _spec()
    spec.components[0].config["instance_type"] = "m5.unlisted"

    estimate = json.loads(_cost(tmp_path, spec, switches=["--json"]))["data"]["estimate"]
    human = _cost(tmp_path, spec)
    compared = _cost(tmp_path, spec, "--compare", "gcp")

    assert estimate["monthly_total"] is None and estimate["priced_subtotal"] > 0
    assert estimate["unpriced_components"] == ["web"]
    assert "Total unknown. No price for web." in human
    assert "Unknown" in next(line for line in compared.splitlines() if "TOTAL" in line)
    assert "Priced subtotal" in compared


def test_the_price_covers_the_machines_that_the_export_creates(tmp_path):
    # The profile name alone does not change the counts, so an export of this design creates two machines.
    spec = _spec(metadata={"workload_profile": "large"})
    machines = CostEngine().estimate(_spec(), require_known=True).monthly_total

    priced = json.loads(_cost(tmp_path, spec, switches=["--json"]))["data"]["estimate"]
    compared = json.loads(_cost(tmp_path, spec, "--providers", "gcp", switches=["--json"], command="compare"))
    assert priced["monthly_total"] == machines
    assert compared["data"]["comparison"]["providers"]["aws"]["monthly_total"] == machines

    # A design that was priced with a profile holds its counts, and keeps its price without the option.
    sized = CostEngine().price(_spec(), workload_profile="large", require_known=True)
    again = json.loads(_cost(tmp_path, sized, switches=["--json"]))["data"]["estimate"]
    assert again["monthly_total"] == sized.cost_estimate.monthly_total > machines


@pytest.mark.parametrize(
    ("service", "config", "reason"),
    [
        ("gke", {"node_count": 1.5}, "GKE node count must be a non-negative integer."),
        ("cloud_sql", {"storage_gb": 10.5}, "Cloud SQL storage must be zero or a whole number of GB."),
        ("cloud_sql", {"availability_type": "GLOBAL"}, "Cloud SQL availability_type must be ZONAL or REGIONAL."),
    ],
)
@pytest.mark.parametrize("command", [["cost"], ["compare", "--providers", "aws"]])
def test_cost_says_which_value_the_exporters_refuse(tmp_path, command, service, config, reason):
    part = Component(id="part", service=service, provider="gcp", label="Part", config=config)
    path = tmp_path / "spec.yaml"
    path.write_text(_spec(provider="gcp", region="us-central1", components=[part], connections=[]).to_yaml())

    result = CliRunner().invoke(app, ["--json", command[0], str(path), *command[1:]])

    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["message"] == reason
