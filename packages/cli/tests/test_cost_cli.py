"""The cost and compare commands price the current design and report what they cannot price."""

from __future__ import annotations

import csv
import json
from io import StringIO

import pytest
from cloudwright.cost import CostEngine
from cloudwright.focus import to_focus_csv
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
    return result.stdout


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


def _row(output: str, name: str) -> list[str]:
    [line] = [line for line in output.splitlines() if line.strip("│┃ ").startswith(name)]
    return [cell.strip() for cell in line.strip("│┃").split("│")]


def test_the_cost_table_compares_with_the_requested_profile(tmp_path):
    # An export creates "large" machines only on request, so the table uses the option and not the metadata.
    shown = _cost(tmp_path, _spec(), "--compare", "GCP", "--workload-profile", "large")
    aws = CostEngine().estimate(_spec(), workload_profile="large", require_known=True).monthly_total
    [gcp] = CostEngine().compare_providers(_spec(), ["gcp"], "large", require_known=True)

    assert _row(shown, "TOTAL") == ["TOTAL", f"${aws:,.2f}", f"${gcp.monthly_total:,.2f}"]
    assert "Priced subtotal" not in shown


def test_the_cost_comparison_uses_the_requested_tier_in_the_table_and_in_json(tmp_path):
    options = ("--compare", "GCP, azure", "--pricing-tier", "spot")
    prices = CostEngine().compare_providers(_spec(), ["gcp", "azure"], pricing_tier="spot", require_known=True)

    data = json.loads(_cost(tmp_path, _spec(), *options, switches=["--json"]))["data"]

    assert [f"${price.monthly_total:,.2f}" for price in prices] == _row(_cost(tmp_path, _spec(), *options), "TOTAL")[2:]
    shown = [(alt["provider"], alt["region"], alt["monthly_total"]) for alt in data["alternatives"]]
    assert shown == [
        ("gcp", "us-central1", prices[0].monthly_total),
        ("azure", "eastus", prices[1].monthly_total),
    ]
    assert "alternatives" not in json.loads(_cost(tmp_path, _spec(), switches=["--json"]))["data"]


@pytest.mark.parametrize("command", [["cost", "--compare", "gcp,azuer"], ["compare", "--providers", "gcp,azuer"]])
def test_a_misspelled_provider_is_refused(tmp_path, command):
    path = tmp_path / "spec.yaml"
    path.write_text(_spec().to_yaml())

    result = CliRunner().invoke(app, [command[0], str(path), *command[1:]])

    assert result.exit_code == 1
    assert "Unknown: azuer. Use aws, gcp, azure, databricks." in " ".join(result.output.replace("│", " ").split())


def test_the_cost_table_shows_a_subtotal_only_for_an_incomplete_total(tmp_path):
    spec = _spec()
    spec.components.append(Component(id="files", service="s3", provider="gcp", label="Files", config={}))
    known = CostEngine().estimate(_spec(), require_known=True).monthly_total

    shown = _cost(tmp_path, spec, "--compare", "azure")
    assert _row(shown, "TOTAL")[1] == "Unknown"
    assert _row(shown, "Priced subtotal")[1] == f"${known:,.2f}"
    assert "A subtotal excludes unpriced components" in shown


def test_the_compare_tables_show_the_design_first_and_mark_an_unknown_total(tmp_path):
    spec = _spec()
    spec.components[0].config["instance_type"] = "m5.unlisted"
    [gcp] = CostEngine().compare_providers(spec, ["gcp"], require_known=True)
    known = CostEngine().estimate(spec, require_known=True).monthly_total

    shown = _cost(tmp_path, spec, "--providers", "gcp", command="compare")

    assert _row(shown, "api") == ["api", "API", "ec2", "compute_engine"]
    assert _row(shown, "AWS")[:4] == ["AWS", "us-east-1", "Unknown", f"${known:,.2f}"]
    assert _row(shown, "AWS")[5] == "(baseline)"
    assert _row(shown, "GCP")[:4] == ["GCP", "us-central1", "Unknown", f"${gcp.priced_subtotal:,.2f}"]

    complete = _cost(tmp_path, _spec(), "--providers", "gcp", command="compare")
    assert _row(complete, "AWS")[2:4] == [f"${CostEngine().estimate(_spec()).monthly_total:,.2f}", "-"]


def test_compare_shows_each_difference(tmp_path):
    services = ["ec2", "s3", "sqs", "eks", "lambda"]
    parts = [Component(id=service, service=service, provider="aws", label=service) for service in services]
    spec = _spec(components=parts, connections=[])
    [gcp] = CostEngine().compare_providers(spec, ["gcp"], require_known=True)
    assert len(gcp.key_differences) == 5
    shown = " ".join(_cost(tmp_path, spec, "--providers", "gcp", command="compare").replace("│", " ").split())
    assert shown.count("instead of") == 5


def test_compare_shows_the_region_that_each_price_uses(tmp_path):
    # A Google Cloud design with an AWS region name exports to us-central1.
    part = Component(id="files", service="cloud_storage", provider="gcp", label="Files", config={"storage_gb": 5})
    spec = _spec(provider="gcp", region="eu-west-1", components=[part], connections=[])

    output = _cost(tmp_path, spec, "--providers", "azure,aws", switches=["--json"], command="compare")

    providers = json.loads(output)["data"]["comparison"]["providers"]
    assert {name: entry["region"] for name, entry in providers.items()} == {
        "gcp": "us-central1",
        "azure": "eastus",
        "aws": "us-east-1",
    }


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
        ("gke", {"node_count": 1.5}, "GKE node count must be a whole number, zero or more."),
        ("cloud_sql", {"storage_gb": 10.5}, "Cloud SQL storage in GB must be a whole number, zero or more."),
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
    assert json.loads(result.output)["error"]["message"] == f"{reason} Check part."


@pytest.mark.parametrize(
    ("case", "saved", "to_file"),
    [
        ("complete", False, False),
        ("transfer-only", False, True),
        ("unpriced-only", False, False),
        ("mixed", True, False),
        ("zero", True, True),
    ],
)
def test_focus_csv_estimate_and_coverage(tmp_path, case, saved, to_file):
    unknown_part = case in {"unpriced-only", "mixed"}
    unknown_transfer = case in {"transfer-only", "mixed"}
    spec = _spec()
    if unknown_part:
        spec.components[0].config["instance_type"] = "m5.unlisted"
    if unknown_transfer:
        spec.connections[0].estimated_monthly_gb = None
    if case == "zero":
        for component in spec.components:
            component.config["count"] = 0
    priced = CostEngine().price(spec, require_known=True)
    path = tmp_path / "spec.yaml"
    path.write_text((priced if saved else spec).to_yaml())
    args = ["cost", str(path), "--focus"]
    if saved:
        args.append("--saved")
    destination = tmp_path / "estimate.csv"
    if to_file:
        args.extend(["-o", str(destination)])

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    exported = destination.read_text() if to_file else result.stdout
    assert exported == to_focus_csv(priced.cost_estimate)
    diagnostics = " ".join(result.stderr.split())
    assert "modeled estimates, not invoiced charges" in diagnostics
    assert ("the CSV has no row for web" in diagnostics) == unknown_part
    assert ("excludes transfer costs for 1 connection." in diagnostics) == unknown_transfer
    rows = list(csv.DictReader(StringIO(exported)))
    assert [row["ResourceId"] for row in rows] == (["api"] if unknown_part else ["web", "api"])
    if case == "zero":
        assert all(float(row["BilledCost"]) == 0 for row in rows)


def test_the_compare_tables_show_text_in_square_brackets(tmp_path):
    spec = _spec(name="Two [red]VMs[/red]")
    spec.components[0].label = "Web [blue]"
    spec.components[1].config["instance_type"] = "m5[/dim]"

    shown = _cost(tmp_path, spec, "--providers", "gcp", command="compare")

    assert "Two [red]VMs[/red]" in shown
    assert _row(shown, "web")[1] == "Web [blue]"
    assert "(m5[/dim])" in shown


def test_the_cost_tables_show_text_in_square_brackets(tmp_path):
    spec = _spec(name="Two [red]VMs[/red]")
    spec.components[0].config["engine"] = "[/dim]"
    for table in ([], ["--compare", "gcp"], ["--carbon"]):
        assert "Two [red]VMs[/red]" in " ".join(_cost(tmp_path, spec, *table).split())
    assert _row(_cost(tmp_path, spec), "web")[4] == "m5.large, [/dim]"


def test_the_compare_table_shows_each_difference_in_a_narrow_terminal(tmp_path):
    spec = _spec()
    spec.components[0].config["instance_type"] = "m5.unlisted-size"
    path = tmp_path / "spec.yaml"
    path.write_text(spec.to_yaml())

    shown = CliRunner().invoke(app, ["compare", str(path), "--providers", "gcp"], env={"COLUMNS": "80"}).output

    text = "".join(line.strip("│┃ ").split("│")[-1].strip() for line in shown.splitlines())
    assert "m5.unlisted-size" in text.replace(" ", "") and "…" not in text


def test_carbon_explains_the_global_grid_fallback(tmp_path):
    output = _cost(tmp_path, _spec(region="unmapped"), "--carbon")
    assert "Grid factor: global fallback" in output
    assert "Power basis" in output
    assert "Modeled operational emissions from electricity use." in output
