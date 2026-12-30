from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cloudwright.cost import CostEngine
from cloudwright.spec import ArchSpec

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "examples/change-review"


def _run(directory, *args):
    env = dict(os.environ, NO_COLOR="1", COLUMNS="140", PYTHON_DOTENV_DISABLED="1")
    if python_path := env.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.pathsep.join(str(Path(path).resolve()) for path in python_path.split(os.pathsep))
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


def _gcp_design(name, region):
    job = {"id": "job", "service": "cloud_run", "provider": "gcp", "label": "Job"}
    return json.dumps({"name": name, "provider": "gcp", "region": region, "components": [job]})


@pytest.mark.parametrize("output_flags", [(), ("--yaml",)])
def test_a_generated_design_with_square_brackets_is_shown_and_saved(tmp_path, monkeypatch, output_flags):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    text = "Shop [/x]"
    spec = ArchSpec.from_file(FIXTURES / "base.yaml").model_copy(update={"name": text})
    spec.components[0].label = text
    next(part for part in spec.components if part.service == "rds").config["engine"] = "[/x]"

    class ModelDouble:
        model_name = "fixture"
        pricing = {"input": 0.0, "output": 0.0}

        def generate(self, messages, system, max_tokens):
            return spec.to_json(), {}

        generate_fast = generate

    monkeypatch.setattr("cloudwright.designer.get_llm", ModelDouble)
    saved = tmp_path / "shop.yaml"
    result = CliRunner().invoke(app, ["design", "Design a small shop", *output_flags, "--output", str(saved)])
    assert result.exit_code == 0, result.output
    assert text in result.output
    assert ArchSpec.from_file(saved).name == text


def test_a_misspelled_provider_is_an_input_error_in_json():
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, ["--json", "cost", str(FIXTURES / "base.yaml"), "--compare", "gpc"])
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "value_error" and "gpc" in error["message"]


@pytest.mark.parametrize("output_flags", [(), ("--yaml",)])
def test_offline_template_has_matching_machine_and_human_requirements(tmp_path, output_flags):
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
    human = _run(tmp_path, *args, *output_flags, "--output", output)
    assert "Design Requirements" in human and "Budget" in human and "violated" in human
    assert "Availability" in human and "unknown" in human
    assert f"{requirements['budget']['overrun']:.2f}" in human
    assert "Pricing confidence" in human and "bundled design with its own instance counts" in human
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


@pytest.mark.parametrize(("flags", "expected_provider"), [((), None), (("--provider", "AWS"), "aws")])
def test_cli_migration_only_constrains_an_explicit_provider(flags, expected_provider, monkeypatch):
    from cloudwright.designer import Architect
    from cloudwright.prompts import MIGRATION_SYSTEM
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    calls = []

    class ModelDouble:
        model_name = "fixture"
        pricing = {"input": 0.0, "output": 0.0}

        def generate(self, messages, system, max_tokens):
            calls.append(system)
            return _gcp_design("Imported GCP plan", "us-central1"), {}

    class FixtureArchitect(Architect):
        def __init__(self, **_):
            super().__init__(llm=ModelDouble(), repair=False)

    monkeypatch.setattr("cloudwright_cli.commands.design.Architect", FixtureArchitect)
    result = CliRunner().invoke(
        app, ["--json", "design", "Migrate our EC2 workload to GCP", "--region", "us-central1", *flags]
    )
    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and calls[0].startswith(MIGRATION_SYSTEM)
    assert ("Cloud provider: aws." in calls[0]) == (expected_provider == "aws")
    data = json.loads(result.stdout)["data"]
    assert data["spec"]["provider"] == "gcp"
    assert data["spec"]["metadata"]["design_pricing"]["provider"] == expected_provider
    limits = {item["name"]: item["status"] for item in data["requirements"]}
    assert limits["region"] == ("violated" if expected_provider else "met")


@pytest.mark.parametrize("missing_sku", [False, True])
def test_multicloud_comparison_discloses_incomplete_totals(tmp_path, missing_sku):
    proposal = ArchSpec.from_file(FIXTURES / "base.yaml")
    for connection in proposal.connections:
        connection.estimated_monthly_gb = 0
    if missing_sku:
        next(component for component in proposal.components if component.id == "web").config["instance_type"] = (
            "m5.unlisted"
        )
    filename = tmp_path / "compare.yaml"
    filename.write_text(proposal.to_yaml())
    output = _run(tmp_path, "cost", filename, "--compare", "gcp")
    total = next(line for line in output.splitlines() if "TOTAL" in line)
    if missing_sku:
        assert "A subtotal excludes unpriced components and unknown transfers." in " ".join(output.split())
        assert "Unknown" in total and "$435.43" not in total
        assert any("Priced subtotal" in line and "$435.43" in line for line in output.splitlines())
    else:
        assert "$575.59" in total


def test_cost_comparison_keeps_subtotals_under_the_correct_provider(monkeypatch):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    compare = CostEngine.compare_providers

    def without_azure(engine, spec, providers, *args, **kwargs):
        assert providers == ["azure", "gcp"]
        return compare(engine, spec, ["gcp"], *args, **kwargs)

    monkeypatch.setattr(CostEngine, "compare_providers", without_azure)
    result = CliRunner().invoke(
        app, ["cost", str(FIXTURES / "base.yaml"), "--compare", "azure,gcp"], env={"COLUMNS": "140"}
    )
    assert result.exit_code == 0, result.output
    row = next(line for line in result.output.splitlines() if "Priced subtotal" in line)
    _, label, baseline, azure, gcp, _ = map(str.strip, row.split("│"))
    assert label == "Priced subtotal" and baseline.startswith("$")
    assert azure == "-" and gcp.startswith("$")


def test_named_gcp_design_uses_the_bundled_template_without_repeating_the_provider(tmp_path):
    data = json.loads(
        _run(tmp_path, "--json", "design", "GCP Google three-tier 3-tier web app on Cloud Run with Cloud SQL")
    )["data"]
    assert data["spec"]["provider"] == "gcp"
    assert data["spec"]["region"] == "us-central1"
    assert data["spec"]["metadata"]["template_name"] == "3-Tier Web Application (GCP)"
    assert data["spec"]["metadata"]["design_pricing"]["provider"] == "gcp"
    assert next(item for item in data["requirements"] if item["name"] == "region")["status"] == "met"


@pytest.mark.parametrize(
    ("region", "location", "status"),
    [
        (None, None, "met"),
        ("europe-west1", None, "violated"),
        ("europe-west1", "europe-west1", "met"),
        ("us-central1", "europe-west1", "violated"),
    ],
)
def test_generated_cli_design_only_constrains_a_supplied_region(monkeypatch, region, location, status):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    messages_sent = []

    class ModelDouble:
        model_name = "fixture"
        pricing = {"input": 0.0, "output": 0.0}

        def generate(self, messages, system, max_tokens):
            messages_sent.append(messages[0]["content"])
            return "Use the Europe region for the job.", {}

        def generate_fast(self, messages, system, max_tokens):
            design = json.loads(_gcp_design("Batch job", "europe-west1"))
            if location:
                design["components"][0]["config"] = {"location": location}
            return json.dumps(design), {}

    monkeypatch.setattr("cloudwright.designer.get_llm", ModelDouble)
    runner = CliRunner()
    args = ["design", "Design a scheduled image quantization architecture", "--provider", "gcp"]
    if region is not None:
        args.extend(("--region", region))
    dry_run = runner.invoke(app, ["--json", "--dry-run", *args])
    assert dry_run.exit_code == 0, dry_run.output
    assert messages_sent == []

    result = runner.invoke(app, ["--json", *args])
    assert result.exit_code == 0, result.output
    preview = json.loads(dry_run.stdout)["data"]["dry_run"]
    assert messages_sent == [preview["user_prompt_preview"]]
    assert preview["constraints"]["regions"] == ([region] if region is not None else [])

    data = json.loads(result.stdout)["data"]
    assert data["spec"]["region"] == "europe-west1"
    assert next(item for item in data["requirements"] if item["name"] == "region")["status"] == status


def test_a_provider_flag_does_not_require_a_region(tmp_path):
    description = "Design an AWS frontend for a Google Cloud database."
    inferred = json.loads(_run(tmp_path, "--json", "--dry-run", "design", description))["data"]["dry_run"]
    explicit = json.loads(_run(tmp_path, "--json", "--dry-run", "design", description, "--provider", "azure"))["data"][
        "dry_run"
    ]
    assert inferred["constraints"]["regions"] == []
    assert explicit["constraints"]["regions"] == []


def test_dry_run_reports_the_configured_openai_model(monkeypatch):
    from cloudwright.llm.openai import FAST_MODEL, GENERATE_MODEL
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    def fail_if_constructed(*args, **kwargs):
        raise AssertionError("dry run constructed a model client")

    monkeypatch.setenv("CLOUDWRIGHT_LLM_PROVIDER", "openai")
    monkeypatch.setattr("cloudwright.designer.get_llm", fail_if_constructed)
    monkeypatch.setattr("cloudwright_cli.commands.design._match_template_for_design", lambda *_: None)
    result = CliRunner().invoke(app, ["--json", "--dry-run", "design", "AWS web app"])
    assert result.exit_code == 0, result.output
    dry_run = json.loads(result.stdout)["data"]["dry_run"]
    assert dry_run["model"] == GENERATE_MODEL
    assert dry_run["stages"] == [
        {"name": "reasoning", "model": GENERATE_MODEL, "max_tokens": 4000},
        {"name": "projection", "model": FAST_MODEL, "max_tokens": 10000},
    ]


def test_dry_run_without_model_configuration_leaves_the_model_unknown(monkeypatch):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    for key in ("CLOUDWRIGHT_LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("cloudwright_cli.commands.design._match_template_for_design", lambda *_: None)
    result = CliRunner().invoke(app, ["--json", "--dry-run", "design", "AWS web app"])
    assert result.exit_code == 0, result.output
    dry_run = json.loads(result.stdout)["data"]["dry_run"]
    assert dry_run["model"] is None and all(stage["model"] is None for stage in dry_run["stages"])


@pytest.mark.parametrize("option", ["--pricing-tier", "--workload-profile"])
def test_dry_run_rejects_pricing_selectors_that_execution_rejects(option):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    for switches in (["--json"], ["--json", "--dry-run"]):
        result = CliRunner().invoke(app, [*switches, "design", "AWS web app", option, "unsupported"])
        assert result.exit_code != 0, result.output
        assert "Unsupported" in result.stdout and "unsupported" in result.stdout


@pytest.mark.parametrize("switches", [["--json"], ["--json", "--dry-run"]])
@pytest.mark.parametrize("option", ["--budget", "--availability"])
def test_a_limit_that_is_not_a_number_stops_the_design_and_the_dry_run(switches, option):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, [*switches, "design", "AWS web app", option, "nan"])
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "value_error" and "finite number" in error["message"]


def test_compare_exposes_priced_subtotals_without_a_model(tmp_path):
    file = FIXTURES / "head-saved.yaml"
    args = ("compare", file, "--providers", "gcp")
    data = json.loads(_run(tmp_path, "--json", *args))["data"]["comparison"]
    assert data["providers"]["aws"]["priced_subtotal"] == 715.75
    for provider in ("aws", "gcp"):
        row = data["providers"][provider]
        assert row["monthly_total"] is None and row["priced_subtotal"] > 0
    human = " ".join(_run(tmp_path, *args).split())
    assert "Priced Subtotal" in human
    assert "Unknown" in human and "$715.75" in human


@pytest.mark.parametrize("missing_sku", [False, True])
def test_single_cloud_cost_discloses_transfer_and_unpriced_items(tmp_path, missing_sku):
    proposal = ArchSpec.from_file(FIXTURES / "base.yaml")
    if missing_sku:
        next(component for component in proposal.components if component.id == "web").config["instance_type"] = (
            "m5.unlisted"
        )
    filename = tmp_path / "proposal.yaml"
    filename.write_text(proposal.to_yaml())

    estimate = json.loads(_run(tmp_path, "--json", "cost", filename))["data"]["estimate"]
    assert estimate["total_complete"] is False
    assert estimate["omitted_transfer_connections"]
    assert estimate["unpriced_components"] == (["web"] if missing_sku else [])
    if missing_sku:
        assert estimate["monthly_total"] is None
        assert estimate["priced_subtotal"] == 435.43
    else:
        assert estimate["priced_subtotal"] == estimate["monthly_total"]

    output = _run(tmp_path, "cost", filename)
    assert "priced subtotal" in output
    assert "Transfer volumes were unavailable" in output
    assert ("Total unknown. No price for web." in output) is missing_sku


def test_design_dry_run_discloses_requirements_and_pricing_inputs(tmp_path):
    output = _run(
        tmp_path,
        "--json",
        "--dry-run",
        "design",
        "A GCP web application",
        "--region",
        "us-central1",
        "--availability",
        "99.95",
        "--pricing-tier",
        "reserved_1yr",
        "--workload-profile",
        "large",
    )
    request = json.loads(output)["data"]["dry_run"]
    assert request["constraints"]["availability"] == pytest.approx(99.95)
    assert request["constraints"]["regions"] == ["us-central1"]
    assert request["pricing_tier"] == "reserved_1yr"
    assert request["workload_profile"] == "large"


def test_multicloud_cost_uses_the_requested_tier_for_the_alternative_column(tmp_path):
    spec = ArchSpec.from_file(FIXTURES / "base.yaml")
    web = next(component for component in spec.components if component.id == "web")
    web.config = {"instance_type": "t3.medium"}
    spec.components = [web]
    spec.connections = []
    filename = tmp_path / "compare.yaml"
    filename.write_text(spec.to_yaml())

    engine = CostEngine()
    [selected] = engine.compare_providers(
        spec, ["gcp"], pricing_tier="reserved_1yr", workload_profile="large", require_known=True
    )
    [default] = engine.compare_providers(spec, ["gcp"])
    assert selected.monthly_total is not None
    assert selected.monthly_total != default.monthly_total
    result = _run(
        tmp_path, "cost", filename, "--compare", "gcp", "--pricing-tier", "reserved_1yr", "--workload-profile", "large"
    )
    total = next(line for line in result.splitlines() if "TOTAL" in line)
    assert f"${selected.monthly_total:,.2f}" in total


def test_human_dry_run_discloses_its_model_projection_and_offline_template(monkeypatch):
    from cloudwright.llm.openai import FAST_MODEL
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    runner = CliRunner()
    template = runner.invoke(app, ["--dry-run", "design", "AWS three-tier 3-tier web app with RDS and ALB"])
    assert template.exit_code == 0, template.output
    assert "Template:" in template.output

    monkeypatch.setenv("CLOUDWRIGHT_LLM_PROVIDER", "openai")
    monkeypatch.setattr("cloudwright_cli.commands.design._match_template_for_design", lambda *_: None)
    generated = runner.invoke(app, ["--dry-run", "design", "AWS web app"])
    assert generated.exit_code == 0, generated.output
    assert f"Projection: {FAST_MODEL}" in generated.output


def test_saved_focus_uses_the_tier_recorded_on_the_quote(tmp_path):
    import csv
    from io import StringIO

    source = ArchSpec.from_file(FIXTURES / "base.yaml")
    source.cost_estimate.pricing_tier = "reserved_1yr"
    source.metadata["design_pricing"] = {"pricing_tier": "on_demand"}
    path = tmp_path / "reserved.yaml"
    path.write_text(source.to_yaml())
    rows = list(csv.DictReader(StringIO(_run(tmp_path, "cost", path, "--saved", "--focus"))))
    assert rows and {row["PricingCategory"] for row in rows} == {"Committed"}


@pytest.mark.parametrize(
    ("place", "options", "template"),
    [
        ("on AWS in me-central1", [], None),
        ("on AWS", [], "Kubernetes Platform (AWS EKS)"),
        ("on GKE", ["--provider", "aws"], "Kubernetes Platform (AWS EKS)"),
    ],
)
def test_the_dry_run_and_the_design_use_the_same_template(monkeypatch, place, options, template):
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    request = f"Build a Kubernetes deployment {place} with k8s, containers, Docker, Helm and pods"
    dry = CliRunner().invoke(app, ["--json", "--dry-run", "design", request, *options])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output)["data"]["dry_run"].get("template") == template
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CLOUDWRIGHT_LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    # Without a template, the design needs a model, and this run does not have one.
    real = json.loads(CliRunner().invoke(app, ["--json", "design", request, *options]).stdout)
    if template:
        assert real["data"]["spec"]["metadata"]["template_name"] == template
    else:
        assert "No LLM provider" in real["error"]["message"]
