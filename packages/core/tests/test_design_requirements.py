from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from cloudwright.cost import CostEngine
from cloudwright.critique import CritiqueFinding, CritiqueReport
from cloudwright.design_constraints import DesignOptions, assess_design
from cloudwright.designer import _OWN_SERVICES, Architect, _build_constraint_prompt, _keeps_transfers
from cloudwright.errors import SpecValueError
from cloudwright.parsing import _parse_arch_spec
from cloudwright.prompts import COMPARISON_SYSTEM, EDIT_RULE, IMPORT_SYSTEM, MIGRATION_SYSTEM
from cloudwright.spec import ArchSpec, Component, Connection, Constraints, CostEstimate
from cloudwright.validator import Validator

FIXTURES = Path(__file__).resolve().parents[3] / "examples/change-review"
TEMPLATE_DESCRIPTION = "AWS three-tier 3-tier web app with RDS and ALB"
GENERATED_DESCRIPTION = "Build the architecture described in the supplied model output."


class ModelDouble:
    model_name = "fixture"
    pricing = {"input": 0.0, "output": 0.0}

    def __init__(self, *, generated=None, repaired=None):
        self.generated = generated
        self.repaired = repaired
        self.calls = []
        self.system_prompts = []
        self.user_prompts = []

    def generate(self, messages, system, max_tokens):
        self.calls.append("generate")
        self.system_prompts.append(system)
        self.user_prompts.append(messages[0]["content"])
        assert self.generated is not None
        return self.generated, {}

    def generate_fast(self, messages, system, max_tokens):
        self.calls.append("generate_fast")
        self.system_prompts.append(system)
        self.user_prompts.append(messages[0]["content"])
        assert self.repaired is not None
        return self.repaired, {}


def _requirements(spec):
    return {item["name"]: item for item in spec.metadata["requirements"]}


@pytest.mark.parametrize("template", [False, True])
def test_template_and_generation_assess_same_requirements(template, monkeypatch):
    baseline = ArchSpec.from_file(FIXTURES / "base.yaml")
    if template:
        monkeypatch.setattr("cloudwright.designer._match_template_for_design", lambda *_: (baseline.model_dump(), 1.0))
    llm = ModelDouble(generated=baseline.to_json())
    architect = Architect(llm=llm, two_stage=False, repair=False)
    limits = Constraints(budget_monthly=500, regions=["us-east-1"], availability=99.99, compliance=["soc2"])
    spec = architect.design(TEMPLATE_DESCRIPTION if template else GENERATED_DESCRIPTION, limits)
    assert llm.calls == ([] if template else ["generate"])
    assert spec.cost_estimate.monthly_total == pytest.approx(575.59)
    results = _requirements(spec)
    assert {name: item["status"] for name, item in results.items()} == {
        "budget": "violated",
        "region": "met",
        "availability": "unknown",
        "policy": "violated",
    }
    assert results["budget"]["overrun"] == pytest.approx(75.59)


def test_shipped_aws_template_runs_offline_and_reports_its_own_budget_overrun():
    llm = ModelDouble()
    limits = Constraints(budget_monthly=500, regions=["us-east-1"], availability=99.99, compliance=["soc2"])
    spec = Architect(llm=llm).design(TEMPLATE_DESCRIPTION, limits, provider="AWS")
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"
    assert spec.provider == "aws"
    assert spec.cost_estimate.monthly_total == pytest.approx(541.59)
    assert next(row.monthly for row in spec.cost_estimate.breakdown if row.component_id == "cdn") == pytest.approx(8.50)
    budget = _requirements(spec)["budget"]
    assert budget["status"] == "violated"
    assert budget["overrun"] == pytest.approx(41.59)


def test_aws_template_cannot_be_moved_to_a_google_region():
    model = ModelDouble()
    spec = Architect(llm=model).design(TEMPLATE_DESCRIPTION, Constraints(regions=["europe-west1"]))

    assert model.calls == []
    assert spec.provider == "aws"
    assert spec.region == "us-east-1"
    assert _requirements(spec)["region"]["status"] == "violated"


@pytest.mark.parametrize(
    ("instruction", "prompt"),
    [
        (f"Compare this {TEMPLATE_DESCRIPTION} against GCP", COMPARISON_SYSTEM),
        (f"Please compare this {TEMPLATE_DESCRIPTION} to a second design", COMPARISON_SYSTEM),
        (f"Can you do a cost comparison of this {TEMPLATE_DESCRIPTION}?", COMPARISON_SYSTEM),
        (f"I want you to compare the {TEMPLATE_DESCRIPTION} against GCP", COMPARISON_SYSTEM),
        (f"I'd like to compare this {TEMPLATE_DESCRIPTION} with GCP", COMPARISON_SYSTEM),
        (f"Generate a cost comparison for a {TEMPLATE_DESCRIPTION}", COMPARISON_SYSTEM),
        ("Plan to migrate from AWS to GCP", MIGRATION_SYSTEM),
        (f"Please give me an AWS versus GCP comparison for an {TEMPLATE_DESCRIPTION}", COMPARISON_SYSTEM),
        (f"Can you please compare this {TEMPLATE_DESCRIPTION} with GCP?", COMPARISON_SYSTEM),
        ("How can we compare RDS and Aurora?", COMPARISON_SYSTEM),
        ("How should I compare Cloud Run and App Engine?", COMPARISON_SYSTEM),
        ("How do you compare ECS and Fargate?", COMPARISON_SYSTEM),
        (f"Estimate the TCO of this {TEMPLATE_DESCRIPTION}", COMPARISON_SYSTEM),
        (f"What is the TCO of this {TEMPLATE_DESCRIPTION} versus GCP?", COMPARISON_SYSTEM),
        ("What would the total cost of ownership be for AWS versus GCP?", COMPARISON_SYSTEM),
        (f"I need a cost comparison for this {TEMPLATE_DESCRIPTION}", COMPARISON_SYSTEM),
        (f"AWS and GCP cost comparison for {TEMPLATE_DESCRIPTION}", COMPARISON_SYSTEM),
        (f"Migrate this {TEMPLATE_DESCRIPTION} to GCP", MIGRATION_SYSTEM),
        ("How can we migrate from AWS to GCP?", MIGRATION_SYSTEM),
        ("How could I re-architect from AWS to Azure?", MIGRATION_SYSTEM),
        ("How can we move to Azure?", MIGRATION_SYSTEM),
        ("How do I transition to Google Cloud?", MIGRATION_SYSTEM),
        ("We would like to migrate from AWS to GCP.", MIGRATION_SYSTEM),
        ("I'd like to migrate from AWS to GCP.", MIGRATION_SYSTEM),
        ("I want to move to Azure.", MIGRATION_SYSTEM),
        ("Move to Google Cloud", MIGRATION_SYSTEM),
        ("We need to transition to Azure", MIGRATION_SYSTEM),
        ("Please transition to serverless", MIGRATION_SYSTEM),
        ("We plan to move to Azure next year", MIGRATION_SYSTEM),
        ("Please move our production workloads to GCP", MIGRATION_SYSTEM),
        (f"Plan a migration of this {TEMPLATE_DESCRIPTION} to GCP", MIGRATION_SYSTEM),
        ("Migrate our existing infrastructure to GCP", MIGRATION_SYSTEM),
        ("We are migrating the payment service", MIGRATION_SYSTEM),
        ("Plan a migration from our current setup to Azure", MIGRATION_SYSTEM),
        ("Can you help me plan a migration from AWS to Azure?", MIGRATION_SYSTEM),
        ("Please explain how to migrate our legacy workloads from Azure to GCP", MIGRATION_SYSTEM),
        ("I need to compare an RDS instance versus Aurora", COMPARISON_SYSTEM),
        ("I need to import our VPC definition", IMPORT_SYSTEM),
        ("I need to import resources from a Pulumi stack", IMPORT_SYSTEM),
        ("How do I import an existing AWS VPC definition?", IMPORT_SYSTEM),
        (f"Import this {TEMPLATE_DESCRIPTION} from Terraform state", IMPORT_SYSTEM),
    ],
)
def test_explicit_intent_routes_even_for_a_strong_bundled_template_match(instruction, prompt):
    payload = ArchSpec.from_file(FIXTURES / "base.yaml").model_copy(update={"name": "From routed model"}).to_json()
    llm = ModelDouble(generated=payload)
    spec = Architect(llm=llm, repair=False).design(instruction)
    assert llm.calls == ["generate"]
    assert llm.system_prompts == [prompt]
    assert spec.name == "From routed model"
    assert "template_name" not in spec.metadata


def test_a_word_that_contains_import_does_not_override_design_intent():
    llm = ModelDouble()
    spec = Architect(llm=llm, repair=False).design(f"{TEMPLATE_DESCRIPTION} for an important application")
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


@pytest.mark.parametrize(
    "product_feature",
    [
        "migrate saved layouts between accounts",
        "migrate their saved layouts from Azure",
        "start a migration of saved layouts from Azure",
        "move to Azure billing settings",
    ],
)
def test_migration_as_a_product_feature_keeps_the_offline_template(product_feature):
    llm = ModelDouble()
    request = f"{TEMPLATE_DESCRIPTION} where customers {product_feature}"
    spec = Architect(llm=llm, repair=False).design(request)
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


def test_csv_import_feature_keeps_the_offline_template():
    llm = ModelDouble()
    spec = Architect(llm=llm, repair=False).design(f"{TEMPLATE_DESCRIPTION} where users can import a CSV file")
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


@pytest.mark.parametrize("action", ["move to checkout", "transition to checkout"])
def test_checkout_feature_keeps_the_offline_template(action):
    llm = ModelDouble()
    spec = Architect(llm=llm).design(f"{TEMPLATE_DESCRIPTION} where customers {action}")
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


def test_architect_infers_the_named_cloud_before_template_selection():
    llm = ModelDouble()
    spec = Architect(llm=llm).design("Google Cloud three-tier 3-tier web app with RDS and ALB and Cloud Run")
    assert llm.calls == []
    assert spec.provider == "gcp"
    assert spec.metadata["template_name"] == "3-Tier Web Application (GCP)"
    assert spec.metadata["design_pricing"]["provider"] == "gcp"


@pytest.mark.parametrize("selector", ["size", "machine_type", "vm_size"])
def test_generated_azure_vm_uses_its_explicit_size_in_pricing_and_export(selector):
    from cloudwright.exporter.terraform import render

    size = "Standard_D2s_v5"
    spec = _parse_arch_spec(
        {
            "name": "Azure VM",
            "provider": "azure",
            "region": "eastus",
            "components": [
                {
                    "id": "web",
                    "service": "virtual_machines",
                    "provider": "azure",
                    "config": {selector: size, "count": 1},
                }
            ],
        },
        None,
    )
    assert "instance_type" not in spec.components[0].config
    assert f'size="{size}"' in render(spec).replace(" ", "")
    assert CostEngine().estimate(spec, require_known=True).monthly_total == pytest.approx(70.08)


def test_a_part_without_a_price_leaves_a_budget_under_the_cap_unknown():
    spec = ArchSpec(
        name="One part without a price",
        components=[Component(id="odd", service="unpriced_example", provider="aws", label="Odd")],
        constraints=Constraints(budget_monthly=500),
    )
    budget = _requirements(assess_design(spec, DesignOptions()))["budget"]
    assert budget["status"] == "unknown"
    assert "no price" in budget["reason"]


def test_a_met_budget_counts_the_prices_that_are_rough_estimates():
    server = Component(
        id="web", service="ec2", provider="aws", label="Web", config={"instance_type": "t3.medium", "count": 1}
    )
    cache = Component(id="cache", service="elasticache", provider="aws", label="Cache")
    limits = Constraints(budget_monthly=5000)

    def reason(*components):
        spec = ArchSpec(name="Rough", region="us-east-1", components=list(components), constraints=limits)
        budget = _requirements(assess_design(spec, DesignOptions()))["budget"]
        assert budget["status"] == "met"
        return budget["reason"]

    assert reason(server) == "Modeled monthly charges fit the budget."
    assert reason(server, cache).endswith("Rough estimates: 1 of 2 component prices.")


def test_a_stale_saved_quote_cannot_satisfy_the_budget():
    saved = ArchSpec.from_file(FIXTURES / "base.yaml")
    saved.cost_estimate = saved.cost_estimate.model_copy(update={"monthly_total": 1})
    saved.constraints = Constraints(budget_monthly=500)
    budget = _requirements(assess_design(saved, DesignOptions()))["budget"]
    assert budget["status"] == "violated"
    assert budget["observed"] == pytest.approx(575.59)


@pytest.mark.parametrize("check", [{"provider": "other"}, {"pricing_tier": "weekly"}, {"workload_profile": "huge"}])
def test_a_refused_design_option_has_a_text_that_callers_may_show(check):
    from cloudwright.errors import SpecValueError

    with pytest.raises(SpecValueError, match="Support|Unsupported"):
        Architect(llm=ModelDouble()).design(TEMPLATE_DESCRIPTION, **check)


def test_modify_reprices_with_the_original_design_settings():
    from cloudwright.cost import CostEngine
    from cloudwright.spec import CostEstimate

    original = ArchSpec.from_file(FIXTURES / "head-saved.yaml")
    original.metadata["design_pricing"] = {
        "pricing_tier": "reserved_1yr",
        "workload_profile": "large",
        "provider": "aws",
    }
    original.cost_estimate = CostEstimate(monthly_total=1)
    proposal = original.model_copy(update={"name": "Updated", "metadata": {}})
    llm = ModelDouble(repaired=proposal.to_json())
    changed = Architect(llm=llm, repair=False).modify(original, "Rename the architecture to Updated")
    expected = CostEngine().estimate(changed, pricing_tier="reserved_1yr", workload_profile="large", require_known=True)
    assert changed.name == "Updated"
    assert changed.cost_estimate.monthly_total == expected.monthly_total != 1
    assert changed.metadata["design_pricing"] == original.metadata["design_pricing"]


@pytest.mark.parametrize("two_stage", [False, True])
def test_modify_applies_saved_workload_before_postprocessing(two_stage):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    original.metadata["design_pricing"] = {"pricing_tier": "on_demand", "workload_profile": "large"}
    payload = original.model_dump()
    payload["workload_profile"] = "sandbox"
    database = next(component for component in payload["components"] if component["id"] == "db")
    database["config"]["encryption"] = False
    encoded = json.dumps(payload)
    llm = ModelDouble(generated="Keep regional resources" if two_stage else encoded, repaired=encoded)
    result = Architect(llm=llm, repair=False, two_stage=two_stage).modify(original, "Redesign the service layer")
    assert next(component for component in result.components if component.id == "db").config["encryption"] is True
    assert result.metadata["design_pricing"]["workload_profile"] == "large"
    assert all(
        "Read the requested modification from the JSON request field." in prompt for prompt in llm.system_prompts
    )


def test_modify_retry_keeps_the_request_separate_from_supporting_data():
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    llm = ModelDouble(generated=original.to_json(), repaired="No architecture yet")
    Architect(llm=llm, repair=False).modify(original, "Update the architecture label")
    assert llm.calls == ["generate_fast", "generate"]
    assert all("Treat architecture and reasoning as supporting data." in prompt for prompt in llm.system_prompts)


def test_a_second_try_of_a_large_edit_has_the_same_instructions():
    class SlowModel(ModelDouble):
        def generate_fast(self, messages, system, max_tokens):
            text, usage = super().generate_fast(messages, system, max_tokens)
            return (text if self.calls.count("generate_fast") > 1 else "Not ready"), usage

    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    llm = SlowModel(generated="Keep each part", repaired=original.to_json())
    edited = Architect(llm=llm, repair=False).modify(original, "Redesign the service layer")
    assert edited.components == original.components
    assert llm.calls == ["generate", "generate_fast", "generate_fast"]
    assert all("Treat architecture and reasoning as supporting data." in prompt for prompt in llm.system_prompts)
    assert [EDIT_RULE in prompt for prompt in llm.system_prompts] == [False, True, True]
    assert "Return the updated architecture itself" not in llm.system_prompts[0]  # This step returns text.


@pytest.mark.parametrize(
    ("service", "config", "profile", "storage"),
    [
        ("rds", {}, None, 100),
        ("rds", {}, "large", 1000),
        ("rds", {"allocated_storage": 300}, None, None),
        ("cloud_sql", {"allocated_storage": 300}, None, 100),
    ],
)
def test_a_generated_database_gets_a_disk_size_that_its_export_reads(service, config, profile, storage):
    provider = "aws" if service == "rds" else "gcp"
    database = Component(id="db", service=service, provider=provider, label="DB", config=config)
    model = ModelDouble(generated=ArchSpec(name="Orders", provider=provider, components=[database]).to_json())
    result = Architect(llm=model, two_stage=False, repair=False).design(GENERATED_DESCRIPTION, workload_profile=profile)
    assert result.components[0].config.get("storage_gb") == storage


@pytest.mark.parametrize(
    ("service", "provider", "config", "count"),
    [
        ("ec2", "aws", {}, 2),
        ("ecs", "aws", {}, 2),
        ("ecs", "aws", {"desired_count": 4}, None),
        ("gke", "gcp", {"node_count": 4}, None),
        ("ec2", "aws", {"desired_count": 4}, 2),
    ],
)
def test_a_generated_component_gets_one_count(service, provider, config, count):
    part = Component(id="web", service=service, provider=provider, label="Web", config=config)
    model = ModelDouble(generated=ArchSpec(name="Orders", provider=provider, components=[part]).to_json())
    result = Architect(llm=model, two_stage=False, repair=False).design(GENERATED_DESCRIPTION)
    assert result.components[0].config.get("count") == count


@pytest.mark.parametrize("two_stage", [False, True])
def test_location_input_stays_in_the_user_messages(two_stage):
    raw = ArchSpec.from_file(FIXTURES / "base.yaml").to_json()
    llm = ModelDouble(generated="Use regional resources" if two_stage else raw, repaired=raw)
    location = "test-region\nzone-b"
    limits = Constraints(regions=[location], compliance=["business-policy"], data_residency=["site-c"])
    Architect(llm=llm, two_stage=two_stage, repair=False).design(GENERATED_DESCRIPTION, limits, provider="aws")
    assert all("Cloud provider: aws." in prompt for prompt in llm.system_prompts)
    assert all("test-region" not in prompt and "business-policy" not in prompt for prompt in llm.system_prompts)
    assert all('"test-region\\nzone-b"' in prompt and "business-policy" in prompt for prompt in llm.user_prompts)


@pytest.mark.parametrize(
    "product_feature",
    [
        "compare plans",
        "compare AWS bills",
        "compare AWS vs GCP invoices",
        "view an AWS cost comparison",
        "view the TCO of their AWS accounts",
    ],
)
def test_product_comparison_feature_does_not_override_template_intent(product_feature):
    llm = ModelDouble()
    spec = Architect(llm=llm, repair=False).design(f"{TEMPLATE_DESCRIPTION} where customers can {product_feature}")
    assert llm.calls == []
    assert spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


def test_provider_reaches_both_steps_of_generated_design():
    payload = ArchSpec.from_file(FIXTURES / "base.yaml").to_json()
    llm = ModelDouble(generated="use a regional three-tier topology", repaired=payload)
    Architect(llm=llm, repair=False).design(GENERATED_DESCRIPTION, provider="gcp")
    assert llm.calls == ["generate", "generate_fast"]
    assert all("Cloud provider: gcp." in prompt for prompt in llm.system_prompts)


@pytest.mark.parametrize("value", ["aws\nteam annotation", "", "unknown-provider"])
def test_invalid_provider_is_rejected_before_template_or_model_use(value):
    llm = ModelDouble(generated=ArchSpec.from_file(FIXTURES / "base.yaml").to_json())
    architect = Architect(llm=llm, repair=False)
    with pytest.raises(ValueError, match="Supported providers") as error:
        architect.design(TEMPLATE_DESCRIPTION, provider=value)
    assert llm.calls == []
    assert "team annotation" not in str(error.value)
    with pytest.raises(ValueError, match="Supported providers"):
        _build_constraint_prompt(Constraints(), provider=value)


@pytest.mark.parametrize("monthly_gb", [None, 0, 1000])
@pytest.mark.parametrize("workload", [None, "large"])
def test_parsed_and_typed_transfer_estimates_agree(monthly_gb, workload):
    spec = ArchSpec.from_file(FIXTURES / "base.yaml")
    connection = next(edge for edge in spec.connections if edge.source == "web")
    components = [item for item in spec.components if item.id in {connection.source, connection.target}]
    spec = spec.model_copy(
        update={
            "components": components,
            "connections": [connection.model_copy(update={"estimated_monthly_gb": monthly_gb})],
        }
    )
    parsed = _parse_arch_spec(spec.model_dump(), Constraints())
    assert parsed.connections[0].estimated_monthly_gb == monthly_gb
    priced = CostEngine().estimate(spec, workload_profile=workload)
    parsed_price = CostEngine().estimate(parsed, workload_profile=workload)
    transfer = 90 if monthly_gb == 1000 or (monthly_gb is None and workload == "large") else 0
    assert priced.data_transfer_monthly == parsed_price.data_transfer_monthly == pytest.approx(transfer)
    assert priced.pricing_confidence == parsed_price.pricing_confidence == ("low" if monthly_gb is None else "high")
    assert (
        priced.omitted_transfer_connections
        == parsed_price.omitted_transfer_connections
        == ([0] if monthly_gb is None and workload is None else [])
    )
    assert (
        priced.defaulted_transfer_connections
        == parsed_price.defaulted_transfer_connections
        == ([0] if monthly_gb is None and workload == "large" else [])
    )


@pytest.mark.parametrize("next_rule", ["original", "different"])
def test_repair_cannot_exchange_a_high_blocker_for_a_critical_one(next_rule, monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    candidate = original.model_copy(update={"name": "worse repair"})
    reports = iter(
        [
            CritiqueReport(40, "F", [CritiqueFinding("high", "linter", "original", "Before")]),
            CritiqueReport(50, "F", [CritiqueFinding("critical", "linter", next_rule, "After")]),
        ]
    )
    monkeypatch.setattr("cloudwright.critique.critique", lambda *args, **kwargs: next(reports))
    llm = ModelDouble(generated=original.to_json(), repaired=candidate.to_json())
    spec = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION)
    assert spec.name == original.name
    assert spec.metadata["critique"]["repair_iterations"] == 1
    assert llm.calls == ["generate", "generate_fast"]


def test_failed_repair_leaves_priced_original_intact(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    blocking = CritiqueReport(40, "F", [CritiqueFinding("high", "linter", "original", "Before")])
    monkeypatch.setattr("cloudwright.critique.critique", lambda *args, **kwargs: blocking)
    llm = ModelDouble(generated=original.to_json(), repaired="invalid response")
    spec = Architect(llm=llm, two_stage=False, max_repair_iters=3).design(GENERATED_DESCRIPTION)
    assert spec.name == original.name
    assert spec.cost_estimate.monthly_total == pytest.approx(575.59)
    assert spec.metadata["critique"]["repair_iterations"] == 1
    assert llm.calls == ["generate", "generate_fast"]


@pytest.mark.parametrize(("profile", "quantity"), [("medium", 3), ("large", 6), ("small", 2)])
@pytest.mark.parametrize("authored", [None, 0, 4])
def test_generated_design_uses_profile_sizing_when_quantity_is_missing(profile, quantity, authored):
    config = {"instance_type": "m5.large"}
    if authored is not None:
        config["count"] = authored
    original = ArchSpec(
        name="Custom generated design",
        components=[Component(id="web", service="ec2", provider="aws", label="Web", config=config)],
    )
    model = ModelDouble(generated=original.to_json())
    result = Architect(llm=model, two_stage=False, repair=False).design(GENERATED_DESCRIPTION, workload_profile=profile)
    assert result.components[0].config["count"] == (quantity if authored is None else authored)
    assert result.cost_estimate is not None
    if profile == "medium" and authored is None:
        repriced = CostEngine().price(result, workload_profile="large")
        assert repriced.components[0].config["count"] == 6


def test_repair_cannot_replace_a_quoted_design_with_failed_pricing_without_a_budget(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    repaired = original.model_copy(update={"name": "Pricing unavailable"})
    actual_price = CostEngine.price

    def price(self, spec, *args, **kwargs):
        if spec.name == repaired.name:
            raise OSError("Catalog unavailable")
        return actual_price(self, spec, *args, **kwargs)

    reports = iter(
        [
            CritiqueReport(40, "F", [CritiqueFinding("high", "linter", "original", "Before")]),
            CritiqueReport(80, "B", []),
        ]
    )
    monkeypatch.setattr(CostEngine, "price", price)
    monkeypatch.setattr("cloudwright.critique.critique", lambda *args, **kwargs: next(reports))
    model = ModelDouble(generated=original.to_json(), repaired=repaired.to_json())
    result = Architect(llm=model, two_stage=False).design(GENERATED_DESCRIPTION)
    assert result.name == original.name
    assert result.cost_estimate.monthly_total == pytest.approx(575.59)


@pytest.mark.parametrize("proposal", ["remove-db", "remove-all", "add-controls"])
def test_automatic_repair_keeps_existing_component_ids(proposal):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    if proposal == "add-controls":
        candidate = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    else:
        components = [
            component for component in original.components if proposal == "remove-db" and component.id != "db"
        ]
        retained = {component.id for component in components}
        connections = [edge for edge in original.connections if edge.source in retained and edge.target in retained]
        candidate = original.model_copy(update={"components": components, "connections": connections})
    candidate.name = "Repair candidate"
    llm = ModelDouble(generated=original.to_json(), repaired=candidate.to_json())
    result = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, Constraints(compliance=["hipaa"]))
    expected = candidate if proposal == "add-controls" else original
    assert result.name == expected.name
    assert {component.id for component in result.components} == {component.id for component in expected.components}
    assert llm.calls == ["generate", "generate_fast"]
    if proposal == "add-controls":
        critique = result.metadata["critique"]
        assert critique["blocking_after"] < critique["blocking_before"]


def _small_design(**database):
    return ArchSpec(
        name="Before",
        provider="aws",
        region="eu-west-1",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", config={"count": 6, "zone": "eu-west-1a"}),
            Component(id="db", service="rds", provider="aws", label="DB", config=database),
        ],
    )


@pytest.fixture
def one_finding(monkeypatch):
    """The review finds one serious problem in the first design, and none in the repair."""

    def critique(spec, *args, **kwargs):
        findings = [CritiqueFinding("high", "linter", "example", "Before")] if spec.name == "Before" else []
        return CritiqueReport(80, "B", findings)

    monkeypatch.setattr("cloudwright.critique.critique", critique)


def _repair(original, candidate, limits=None):
    candidate.name = "After"
    llm = ModelDouble(generated=original.to_json(), repaired=candidate.to_json())
    result = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, limits)
    assert llm.calls == ["generate", "generate_fast"]
    return result


@pytest.mark.parametrize("count", [1, None])
def test_a_repair_keeps_the_places_and_the_counts_of_the_design(one_finding, count):
    original = _small_design()
    candidate = original.model_copy(update={"region": "us-east-1", "provider": "gcp"}, deep=True)
    web, database = candidate.components
    web.config = {"desired_count": 1, "region": "us-east-1", "auto_scaling": True}
    if count is not None:
        web.config["count"] = count
    database.config["region"] = "us-east-1"
    result = _repair(original, candidate)
    assert (result.name, result.provider, result.region) == ("After", "aws", "eu-west-1")
    web, database = result.components
    assert {key: web.config[key] for key in ("count", "zone", "auto_scaling")} == {
        "count": 6,
        "zone": "eu-west-1a",
        "auto_scaling": True,
    }
    assert not {"region", "desired_count"} & web.config.keys()
    assert "region" not in database.config


@pytest.mark.parametrize("change", [{"service": "lambda"}, {"provider": "gcp"}])
def test_a_repair_cannot_replace_a_component(one_finding, change):
    original = _small_design()
    candidate = original.model_copy(deep=True)
    candidate.components[0] = candidate.components[0].model_copy(update=change)
    assert _repair(original, candidate).name == "Before"


@pytest.mark.parametrize(
    ("connections", "name"),
    [
        ([], "Before"),
        ([{"source": "web", "target": "db", "estimated_monthly_gb": 1}], "Before"),
        ([{"source": "web", "target": "lb", "estimated_monthly_gb": 1000}], "Before"),
        ([{"source": "web", "target": "db", "protocol": "TLS"}], "After"),
        ([{"source": "web", "target": "db", "protocol": name} for name in ("SSL", "TLS")], "Before"),
        # The first link is the old one, so its volume stays. The second one is new.
        ([{"source": "web", "target": "db"}, {"source": "web", "target": "db", "protocol": "TLS"}], "After"),
        ([{"source": "web", "target": "lb", "estimated_monthly_gb": 1000}, {"source": "lb", "target": "db"}], "After"),
        ([{"source": "web", "target": "lb"}, {"source": "lb", "target": "db", "estimated_monthly_gb": 1000}], "After"),
    ],
)
def test_a_repair_cannot_lose_a_connection_or_its_volume(one_finding, connections, name):
    original = _small_design()
    original.connections = [Connection(source="web", target="db", estimated_monthly_gb=1000)]
    candidate = original.model_copy(deep=True)
    candidate.components.append(Component(id="lb", service="alb", provider="aws", label="LB"))
    candidate.connections = [Connection(**connection) for connection in connections]
    result = _repair(original, candidate)
    assert result.name == name
    assert sum(connection.estimated_monthly_gb or 0 for connection in result.connections) == 1000


@pytest.mark.parametrize(
    ("known", "repaired", "kept"),
    [
        ("web-db 1000", "web-lb 1000, lb-db 1000", True),
        ("web-db 1000", "web-lb 10, lb-db 1000", False),
        ("web-db 1000", "web-lb 1000, lb-db 1", False),
        ("web-db 1000", "web-lb ?, lb-db ?", False),
        ("web-db 1000", "web-waf 1000, waf-lb 1, lb-db 1000", False),
        ("web-db 1000", "web-waf 1000, waf-lb ?, lb-db ?", True),
        ("web-db 1000", "web-cache 1000, web-lb ?, lb-db ?", False),
        ("web-db 1000", "web-lb ?, lb-db ?, jobs-db 1000", False),
        ("web-db 1000", "web-lb 0, lb-db 1000", False),
        ("web-db 1000, web-cache 20", "web-lb 1000, lb-db 1000, web-proxy 20, proxy-cache 20", True),
        ("web-db 1000, web-cache 20", "web-lb 1000, lb-db 1000, lb-cache 20", False),
        ("web-db 1000", "web-cache 1000, web-lb 10, lb-db 10", False),
        ("web-db 1000", "web-lb 10, lb-db 10, jobs-db 1000", False),
        ("web-db 1000", "web-db 10, web-lb 990, lb-db 990", False),
        ("web-db 1000, jobs-db 10", "web-lb 10, jobs-lb 1000, lb-db 1010", False),
        ("web-db 1000, jobs-db 1000", "web-lb ?, jobs-lb ?, lb-db 1000, db-copy 1000", False),
        ("web-db 1000, jobs-db 1000", "web-lb ?, jobs-lb ?, lb-db 2000", True),
        ("web-db 1000, web-lb 500", "web-lb 1000, lb-db ?", False),
        ("web-db 1000, web-lb 500", "web-lb 1500, lb-db ?", True),
        ("web-db 9, jobs-cache 9", "web-lb 9, jobs-lb 9, lb-proxy 9, proxy-db 9, proxy-cache 9", False),
        ("web-db 9, jobs-cache 9", "web-lb 9, jobs-lb 9, lb-proxy 18, proxy-db 9, proxy-cache 9", True),
        ("web-db 9, jobs-cache 9", "web-lb 9, jobs-lb 9, lb-proxy ?, proxy-db 9, proxy-cache 9", True),
        ("web-db 9", "web-lb ?, lb-db ?, web-cache 9, cache-web ?", False),
        ("web-db 9", "web-lb ?, lb-db ?, db-copy 9, copy-db 9", False),
        ("web-db 9", "web-lb ?, lb-db ?, web-proxy ?, proxy-lb 9", True),
        # The larger volume has one route, and the smaller one has two.
        ("web-db 5, web-cache 9", "web-lb 9, lb-db 9, lb-cache 9, web-proxy 5, proxy-db 5", True),
        ("web-db ?", "web-lb ?, lb-db ?", True),
        ("web-db ?", "web-lb ?, db-lb ?", False),
        ("web-db ?", "", False),
    ],
)
def test_a_new_route_carries_the_volume_of_the_old_connection(known, repaired, kept):
    def links(text):
        rows = [row.split() for row in text.split(", ") if row]
        ends = [(*pair.split("-"), None if gb == "?" else float(gb)) for pair, gb in rows]
        return [Connection(source=source, target=target, estimated_monthly_gb=gb) for source, target, gb in ends]

    assert _keeps_transfers(links(known), links(repaired)) is kept


def test_a_repair_keeps_the_volume_of_each_parallel_connection(one_finding):
    original = _small_design()
    original.connections = [Connection(source="web", target="db", estimated_monthly_gb=gb) for gb in (None, 1000)]
    result = _repair(original, original.model_copy(deep=True))
    assert [connection.estimated_monthly_gb for connection in result.connections] == [None, 1000]


def test_the_volumes_of_a_workload_profile_cannot_hide_a_lost_volume(one_finding):
    original = _small_design()
    original.components.append(Component(id="lb", service="alb", provider="aws", label="LB"))
    original.connections = [
        Connection(source="web", target="db", estimated_monthly_gb=100),
        Connection(source="lb", target="web"),
        Connection(source="lb", target="db"),
    ]
    candidate = original.model_copy(update={"name": "After"}, deep=True)
    for connection, volume in zip(candidate.connections, (1, 200, 200)):
        connection.estimated_monthly_gb = volume
    llm = ModelDouble(generated=original.to_json(), repaired=candidate.to_json())
    result = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, workload_profile="medium")
    assert result.name == "Before"


def test_two_connections_cannot_share_one_volume_after_a_repair(one_finding):
    original = _small_design()
    original.components.append(Component(id="jobs", service="ec2", provider="aws", label="Jobs"))
    original.connections = [Connection(source=part, target="db", estimated_monthly_gb=1000) for part in ("web", "jobs")]
    candidate = original.model_copy(deep=True)
    candidate.components.append(Component(id="lb", service="alb", provider="aws", label="LB"))
    links = [("web", "lb", None), ("jobs", "lb", None), ("lb", "db", 1000)]
    candidate.connections = [Connection(source=a, target=b, estimated_monthly_gb=gb) for a, b, gb in links]
    assert _repair(original, candidate).name == "Before"


def test_a_repair_can_reroute_a_connection_with_a_profile_volume(one_finding):
    original = _small_design()
    original.connections = [Connection(source="web", target="db")]
    candidate = original.model_copy(update={"name": "After"}, deep=True)
    candidate.components.append(Component(id="lb", service="alb", provider="aws", label="LB"))
    candidate.connections = [Connection(source="web", target="lb"), Connection(source="lb", target="db")]
    llm = ModelDouble(generated=original.to_json(), repaired=candidate.to_json())
    result = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, workload_profile="medium")
    assert result.name == "After"


def test_a_repair_cannot_list_a_component_twice(one_finding):
    original = _small_design()
    candidate = original.model_copy(deep=True)
    candidate.components.append(candidate.components[0])
    assert _repair(original, candidate).name == "Before"


def test_a_repair_cannot_add_a_count_to_a_component_without_one(one_finding):
    original = _small_design()
    original.components.append(
        Component(id="cluster", service="databricks_cluster", provider="databricks", label="Jobs", config={})
    )
    candidate = original.model_copy(deep=True)
    candidate.components[1].config["instance_count"] = 9
    candidate.components[2].config.update(num_workers=9, min_workers=9, max_workers=9)
    result = _repair(original, candidate)
    assert result.name == "After"
    assert "instance_count" not in result.components[1].config
    assert not {"num_workers", "min_workers", "max_workers"} & result.components[2].config.keys()


def test_a_repair_cannot_hide_a_budget_overrun_with_an_unknown_size(one_finding):
    original = _small_design(instance_class="db.r5.4xlarge")
    candidate = original.model_copy(deep=True)
    candidate.components[1].config["instance_class"] = "db.zz9.huge"
    result = _repair(original, candidate, Constraints(budget_monthly=300))
    assert result.name == "Before"
    assert _requirements(result)["budget"]["status"] == "violated"


def test_a_repair_can_fix_a_single_zone_database_under_an_availability_target(one_finding):
    original = _small_design(multi_az=False)
    limits = Constraints(availability=99.99)
    before = assess_design(original.model_copy(update={"constraints": limits}), DesignOptions())
    assert _requirements(before)["availability"]["status"] == "violated"
    candidate = original.model_copy(deep=True)
    candidate.components[1].config["multi_az"] = True
    result = _repair(original, candidate, limits)
    assert result.name == "After" and result.components[1].config["multi_az"] is True
    assert _requirements(result)["availability"]["status"] == "unknown"


def test_a_repair_cannot_break_the_availability_target(one_finding):
    limits = Constraints(availability=99.99)
    original = _small_design(multi_az=True)
    candidate = original.model_copy(deep=True)
    candidate.components[1].config["multi_az"] = False
    assert _repair(original, candidate, limits).name == "Before"


@pytest.mark.parametrize("two_stage", [False, True])
@pytest.mark.parametrize("request_text", ["Serve orders on a GKE cluster with Cloud SQL", "Build a web service"])
def test_a_request_without_a_provider_name_does_not_require_aws(request_text, two_stage):
    google = ArchSpec(
        name="Orders",
        provider="gcp",
        region="us-central1",
        components=[Component(id="api", service="cloud_run", provider="gcp", label="API")],
    )
    llm = ModelDouble(generated=google.to_json(), repaired=google.to_json())
    spec = Architect(llm=llm, two_stage=two_stage, repair=False).design(request_text)
    assert not any("Cloud provider:" in prompt for prompt in llm.system_prompts)
    assert spec.metadata["design_pricing"]["provider"] is None
    assert _requirements(spec)["region"]["status"] == "unknown"


@pytest.mark.parametrize(
    ("instruction", "moves", "provider", "status"),
    [
        ("Move it all to Google Cloud", True, None, "unknown"),
        ("Move the files to GCS", True, None, "unknown"),
        ("Rename the store", True, "aws", "violated"),
        ("Add a login with Azure AD", False, "aws", "met"),
        ("Keep it on AWS, not GCP", False, "aws", "met"),
    ],
)
def test_only_a_requested_move_ends_the_first_provider_requirement(instruction, moves, provider, status):
    store = Component(id="store", service="s3", provider="aws", label="Store")
    original = ArchSpec(name="Files", provider="aws", region="us-east-1", components=[store])
    original = assess_design(original, DesignOptions(provider="aws"))
    moved = store.model_copy(update={"service": "cloud_storage", "provider": "gcp"})
    google = original.model_copy(update={"provider": "gcp", "region": "us-central1", "components": [moved]})
    answer = (google if moves else original).to_json()
    llm = ModelDouble(generated=answer, repaired=answer)
    updated = Architect(llm=llm, two_stage=False, repair=False).modify(original, instruction)
    assert updated.metadata["design_pricing"]["provider"] == provider
    assert _requirements(updated)["region"]["status"] == status


def test_a_template_takes_a_region_that_the_catalog_does_not_price():
    llm = ModelDouble()
    spec = Architect(llm=llm).design(TEMPLATE_DESCRIPTION, Constraints(regions=["eu-central-1"]))
    assert llm.calls == []
    assert spec.region == "eu-central-1"
    assert _requirements(spec)["region"]["status"] == "unknown"


def test_a_region_of_another_cloud_leaves_out_the_aws_template():
    parts = [Component(id="web", service="cloud_run", provider="gcp", label="Web")]
    google = ArchSpec(name="Shop", provider="gcp", region="europe-west1", components=parts)
    llm = ModelDouble(generated=google.to_json())
    request = "three-tier 3-tier web app with RDS and ALB"
    assert Architect(llm=llm, two_stage=False, repair=False).design(request).metadata["template_name"]
    spec = Architect(llm=llm, two_stage=False, repair=False).design(request, Constraints(regions=["europe-west1"]))
    assert spec.name == "Shop"


def test_an_edit_of_a_second_cloud_that_was_there_keeps_the_provider_requirement():
    parts = [
        Component(id="store", service="s3", provider="aws", label="Store"),
        Component(id="copy", service="cloud_storage", provider="gcp", label="Copy"),
    ]
    original = ArchSpec(name="Files", provider="aws", region="us-east-1", components=parts)
    original = assess_design(original, DesignOptions(provider="aws"))
    llm = ModelDouble(generated=original.to_json(), repaired=original.to_json())
    updated = Architect(llm=llm, two_stage=False, repair=False).modify(original, "Rename the GCP bucket")
    assert _requirements(updated)["region"]["status"] == "violated"


@pytest.mark.parametrize("words", ["web app service with RDS and ALB", "web app with RDS, ALB and Redis pub/sub"])
def test_common_words_do_not_leave_out_the_aws_template(words):
    llm = ModelDouble()
    spec = Architect(llm=llm).design(f"three-tier 3-tier {words}")
    assert llm.calls == [] and spec.metadata["template_name"] == "3-Tier Web Application (AWS)"


@pytest.mark.parametrize("location", [None, "US"])
def test_a_provider_requirement_accepts_a_group_of_google_regions(location):
    bucket = Component(id="store", service="cloud_storage", provider="gcp", label="Store")
    bucket.config = {"location": location} if location else {}
    spec = ArchSpec(name="Files", provider="gcp", region="us-central1", components=[bucket])
    assert _requirements(assess_design(spec, DesignOptions(provider="gcp")))["region"]["status"] == "met"


@pytest.mark.parametrize("cloud", ["aws", "gcp", "azure"])
def test_a_region_name_in_a_request_belongs_to_one_cloud(cloud):
    names = {
        "aws": "us-east-1 us-gov-west-1 us-iso-east-1 us-isob-east-1 eu-central-1 ap-southeast-2 ca-west-1 il-central-1 cn-northwest-1",
        "gcp": "us-central1 us-south1 northamerica-northeast1 europe-west12 asia-southeast2 me-central1 africa-south1",
        "azure": "eastus westus3 centralus southcentralus northeurope uksouth germanywestcentral southafricanorth"
        " australiacentral2 australiasoutheast southeastasia centralindia jioindiawest newzealandnorth usgovvirginia"
        " usdodeast chinanorth3 taiwannorth",
    }
    for name in names[cloud].split():
        shown = {owner for owner, pattern in _OWN_SERVICES.items() if pattern.search(f"build it in {name} now")}
        assert shown == {cloud}, name


@pytest.mark.parametrize("words", ["my-app-1", "southwest airlines", "users in west europe", "east-west traffic"])
def test_other_words_do_not_read_as_a_region(words):
    assert not any(pattern.search(words) for pattern in _OWN_SERVICES.values())


@pytest.mark.parametrize("service", ["on GKE", "on AKS", "in me-central1", "in uksouth", "with Cloud Functions"])
def test_a_service_of_another_cloud_leaves_out_the_aws_template(service):
    request = "Build a Kubernetes deployment {} with k8s, containers, Docker, Helm and pods"
    parts = [Component(id="jobs", service="gke", provider="gcp", label="Jobs")]
    google = ArchSpec(name="Cluster", provider="gcp", region="us-central1", components=parts)
    llm = ModelDouble(generated=google.to_json())
    architect = Architect(llm=llm, two_stage=False, repair=False)
    assert architect.design(request.format("on EKS")).metadata["template_name"]
    assert llm.calls == []
    assert architect.design(request.format(service)).name == "Cluster"
    # A cloud in the text does not hide the contradiction. The option of the user decides.
    assert architect.design(request.format(f"on AWS {service}")).name == "Cluster"
    assert architect.design(request.format(service), provider="aws").metadata["template_name"]


@pytest.mark.parametrize("prompt", [IMPORT_SYSTEM, MIGRATION_SYSTEM, COMPARISON_SYSTEM])
def test_each_prompt_for_a_new_design_gives_the_form_of_the_answer(prompt):
    assert prompt.count('"components": [') == prompt.count('"connections": [') == 1
    form = prompt[prompt.index('"components": [') :]
    assert all(f'"{name}":' in form for name in ("id", "service", "provider", "label", "config", "source", "target"))
    assert "{SERVICE_KEYS}" not in prompt and "{{" not in prompt


EMPTY_ANSWERS = [
    {"provider": "aws", "services": [{"id": "db", "service": "rds"}]},  # The form that a real model invented.
    {"name": "Orders", "components": []},
    {"architecture": {"name": "Orders"}},
    {"name": "Orders", "components": {"db": {"service": "rds"}}},
    {"name": "Orders", "components": ["rds"]},
    {"name": "Orders", "components": [{"id": "db"}]},
    [],
]


@pytest.mark.parametrize("two_stage", [False, True])
@pytest.mark.parametrize("answer", EMPTY_ANSWERS)
def test_an_answer_without_components_gets_a_second_try_and_then_an_error(answer, two_stage):
    class Forgetful(ModelDouble):
        tries = 0

        def generate_fast(self, messages, system, max_tokens):
            return self.answer(messages), {}

        def generate(self, messages, system, max_tokens):
            return ("Use RDS", {}) if two_stage else (self.answer(messages), {})

        def answer(self, messages):
            self.tries += 1
            assert ("non-empty" in messages[-1]["content"]) == (self.tries > 1)
            return self.repaired if self.repaired and self.tries > 1 else json.dumps(answer)

    parts = [Component(id="db", service="rds", provider="aws", label="DB")]
    good = ArchSpec(name="Orders", provider="aws", components=parts).to_json()
    for form in (good, json.dumps({"architecture": json.loads(good)})):
        architect = Architect(llm=Forgetful(repaired=form), two_stage=two_stage, repair=False)
        assert [part.id for part in architect.design(GENERATED_DESCRIPTION).components] == ["db"]
    llm = Forgetful()
    with pytest.raises(SpecValueError, match="did not return any components"):
        Architect(llm=llm, two_stage=two_stage, repair=False).design(GENERATED_DESCRIPTION)
    assert llm.tries == 2


def test_a_component_without_a_connection_does_not_get_an_invented_one():
    parts = [
        Component(id=service, service=service, provider="aws", label=service, tier=tier)
        for service, tier in (("ecs", 2), ("sqs", 3), ("kms", 4), ("iam", 4))
    ]
    links = [Connection(source="ecs", target="sqs", protocol="HTTPS", port=443)]
    generated = ArchSpec(name="Orders", provider="aws", components=parts, connections=links)
    spec = Architect(llm=ModelDouble(generated=generated.to_json()), two_stage=False, repair=False).design("Orders")
    assert spec.connections == links


def test_a_design_without_components_meets_no_requirement():
    limits = Constraints(budget_monthly=100, regions=["us-east-1"], data_residency=["us"])
    spec = ArchSpec(name="Empty", provider="aws", region="us-east-1", constraints=limits)
    results = _requirements(assess_design(spec, DesignOptions(provider="aws")))
    assert {results[name]["status"] for name in ("budget", "region")} == {"unknown"}
    assert {results[name]["reason"] for name in ("budget", "region")} == {"The design has no components."}


@pytest.mark.parametrize("limit", ["budget_monthly", "availability"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_design_request_needs_finite_limits(limit, value):
    llm = ModelDouble()
    with pytest.raises(SpecValueError, match="must be a finite number"):
        Architect(llm=llm).design(TEMPLATE_DESCRIPTION, Constraints(**{limit: value}))


def test_a_refused_quantity_shows_its_reason_without_a_budget():
    proposal = _small_design()
    proposal.components[0].config["count"] = -1
    budget = _requirements(assess_design(proposal, DesignOptions()))["budget"]
    assert budget["status"] == "unknown" and "count of web" in budget["reason"]


def test_a_long_run_of_spaces_does_not_slow_down_the_request_check():
    start = time.perf_counter()
    Architect._select_system_prompt("a. " + " " * 60000 + "x")
    assert time.perf_counter() - start < 5


def test_an_explicit_modify_request_can_remove_a_component():
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    candidate = original.model_copy(deep=True)
    candidate.components = [component for component in candidate.components if component.id != "db"]
    candidate.connections = [edge for edge in candidate.connections if "db" not in (edge.source, edge.target)]
    llm = ModelDouble(repaired=candidate.to_json())
    updated = Architect(llm=llm, repair=False).modify(original, "Remove the db component")
    assert {component.id for component in updated.components} == {component.id for component in candidate.components}


def test_equal_finding_count_repair_cannot_drop_known_pricing(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    components = [
        node.model_copy(update={"config": {**node.config, "instance_type": "m9.unpriced"}})
        if node.id == "web"
        else node
        for node in original.components
    ]
    repaired = original.model_copy(update={"name": "unpriced", "components": components})
    blocking = CritiqueReport(40, "F", [CritiqueFinding("high", "linter", "original", "Before")])
    monkeypatch.setattr("cloudwright.critique.critique", lambda *args, **kwargs: blocking)
    llm = ModelDouble(generated=original.to_json(), repaired=repaired.to_json())
    limits = Constraints(budget_monthly=500, regions=["us-east-1"])
    spec = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, limits)
    assert spec.name == original.name
    assert _requirements(spec)["budget"]["overrun"] == pytest.approx(75.59)


def test_generated_location_and_topology_are_evaluated_without_silent_rewrite():
    original = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    components = [
        node.model_copy(update={"config": {**node.config, "multi_az": False}}) if node.id == "db" else node
        for node in original.components
    ]
    raw = original.model_copy(update={"components": components}).model_dump()
    raw["workload_profile"] = "sandbox"
    constraints = Constraints(budget_monthly=0, regions=["eu-west-1"], availability=99.99, compliance=["unsupported"])
    llm = ModelDouble(generated=json.dumps(raw))
    spec = Architect(llm=llm, two_stage=False, repair=False).design(GENERATED_DESCRIPTION, constraints)
    assert spec.region == "us-east-1"
    by_name = _requirements(spec)
    assert {name: item["status"] for name, item in by_name.items()} == {
        "budget": "violated",
        "region": "violated",
        "availability": "violated",
        "policy": "unknown",
    }
    assert by_name["budget"]["limit"] == 0


def test_production_sizing_retains_explicit_single_zone():
    approved = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    next(node for node in approved.components if node.id == "db").config["multi_az"] = False
    limits = Constraints(availability=99.99)
    generated = _parse_arch_spec(approved.model_dump(), limits)
    assert next(node for node in generated.components if node.id == "db").config["multi_az"] is False
    assert _requirements(assess_design(generated, DesignOptions()))["availability"]["status"] == "violated"


def test_gcp_export_region_override_is_part_of_the_scope():
    source = ArchSpec(
        name="Google deployment",
        provider="gcp",
        region="us-central1",
        constraints=Constraints(regions=["us-central1"]),
        metadata={"gcp_region": "europe-west1"},
    )
    assert _requirements(assess_design(source, DesignOptions(provider="gcp")))["region"]["status"] == "violated"


def test_region_scope_does_not_accept_a_region_from_another_provider():
    spec = ArchSpec(
        name="Google deployment",
        provider="gcp",
        region="us-east-1",
        constraints=Constraints(regions=["us-east-1"]),
    )
    assert _requirements(assess_design(spec, DesignOptions(provider="gcp")))["region"]["status"] == "violated"


def test_gcp_compute_zone_is_part_of_the_effective_deployment_region():
    spec = ArchSpec(
        name="Google deployment",
        provider="gcp",
        region="us-central1",
        constraints=Constraints(regions=["us-central1"]),
        components=[
            Component(
                id="compute",
                service="compute_engine",
                provider="gcp",
                label="Compute",
                config={"zone": "europe-west1-b"},
            ),
        ],
    )
    assert _requirements(assess_design(spec, DesignOptions(provider="gcp")))["region"]["status"] == "violated"


def test_cloud_sql_keeps_the_explicit_terraform_tier():
    from cloudwright.exporter.terraform.gcp import render_resource

    raw = {
        "name": "Google deployment",
        "provider": "gcp",
        "region": "us-central1",
        "components": [
            {"id": "db", "service": "cloud_sql", "provider": "gcp", "label": "DB", "config": {"tier": "db-f1-micro"}}
        ],
    }
    spec = _parse_arch_spec(raw, None)
    database = spec.components[0]
    assert "instance_class" not in database.config
    assert 'tier = "db-f1-micro"' in render_resource(database, spec)


def test_explicit_zero_allows_a_known_budget_pass_independently_of_policy():
    original = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    limits = Constraints(budget_monthly=1000, regions=["us-east-1"], compliance=["soc2"])
    connected = _parse_arch_spec(original.model_dump(), limits)
    connections = [edge.model_copy(update={"estimated_monthly_gb": 0}) for edge in connected.connections]
    provided = connected.model_copy(update={"connections": connections})
    llm = ModelDouble(generated=provided.to_json())
    spec = Architect(llm=llm, two_stage=False, repair=False).design(
        GENERATED_DESCRIPTION,
        limits,
        pricing_tier="reserved_1yr",
        workload_profile="large",
    )
    assert all(edge.estimated_monthly_gb == 0 for edge in spec.connections)
    expected = CostEngine().estimate(
        provided, pricing_tier="reserved_1yr", workload_profile="large", require_known=True
    )
    assert spec.cost_estimate.monthly_total == expected.monthly_total
    assert spec.cost_estimate.data_transfer_monthly == 0
    assert spec.cost_estimate.defaulted_transfer_connections == []
    assert _requirements(spec)["budget"]["status"] == "met"
    assert _requirements(spec)["policy"]["status"] == "violated"


def test_hipaa_high_failures_cannot_pass_a_design_requirement():
    proposal = ArchSpec(
        name="Encrypted storage only",
        provider="aws",
        region="us-east-1",
        constraints=Constraints(compliance=["hipaa"]),
        components=[Component(id="store", service="s3", provider="aws", label="Store", config={"encryption": True})],
    )
    validation = Validator().validate(proposal, compliance=["hipaa"])[0]
    assert validation.passed
    assert any(not check.passed and check.severity == "high" for check in validation.checks)
    assert _requirements(assess_design(proposal, DesignOptions()))["policy"]["status"] == "violated"


@pytest.mark.parametrize(("component_id", "quantity"), [("web", "count"), ("db", "storage_gb")])
def test_negative_resource_quantity_cannot_reduce_a_hard_budget(component_id, quantity):
    proposal = ArchSpec.from_file(FIXTURES / "base.yaml")
    proposal.constraints = Constraints(budget_monthly=500)
    for connection in proposal.connections:
        connection.estimated_monthly_gb = 0
    assert _requirements(assess_design(proposal, DesignOptions()))["budget"]["status"] == "violated"
    next(component for component in proposal.components if component.id == component_id).config[quantity] = -1
    assessed = assess_design(proposal, DesignOptions())
    assert assessed.cost_estimate is None
    budget = _requirements(assessed)["budget"]
    assert budget["status"] == "unknown"
    assert "quantities" in budget["reason"]
    assert "observed" not in budget


@pytest.mark.parametrize(
    ("framework", "check", "region", "requested", "passed"),
    [
        ("gdpr", "data_residency", "us-east-1", ["eu-west-1"], False),
        ("gdpr", "data_residency", "eu-west-1", ["us-east-1"], False),
        ("gdpr", "data_residency", "eu-west-1", ["eu-west-1", "eu-central-1"], True),
        ("gdpr", "data_residency", "eu-west-1", [], True),
        ("fedramp", "authorized_regions", "eu-west-1", ["us-east-1"], False),
    ],
)
def test_a_policy_check_reads_the_region_of_the_design(framework, check, region, requested, passed):
    spec = ArchSpec(name="Files", region=region, constraints=Constraints(regions=requested))
    [result] = Validator().validate(spec, compliance=[framework])
    [found] = [item for item in result.checks if item.name == check]
    assert found.passed is passed


@pytest.mark.parametrize("with_pipeline", [False, True])
def test_selected_soc2_low_failure_is_a_violated_design_policy(with_pipeline):
    proposal = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    proposal.constraints = Constraints(compliance=["soc2"])
    if with_pipeline:
        proposal.components.append(Component(id="pipeline", label="CI/CD", provider="aws", service="codepipeline"))
    validation = Validator().validate(proposal, compliance=["soc2"])[0]
    assert validation.passed
    failures = [(check.name, check.severity) for check in validation.checks if not check.passed]
    assert failures == ([] if with_pipeline else [("change_management", "low")])
    assessment = _requirements(assess_design(proposal, DesignOptions()))
    assert assessment["policy"]["status"] == ("met" if with_pipeline else "violated")


@pytest.mark.parametrize(
    "instruction",
    [
        "Can we compare an RDS instance and Aurora?",
        "RDS vs Aurora",
        "Comparing RDS and Aurora",
        "DynamoDB versus Cloud SQL",
        "AWS vs Google Cloud for our workload",
        "AWS EC2 vs GCP Compute Engine for batch processing",
        "Review our web tier. Then compare AWS and Azure for deployment.",
    ],
)
def test_explicit_service_comparison_uses_the_single_comparison_model_call(instruction):
    candidate = ArchSpec.from_file(FIXTURES / "base.yaml")
    llm = ModelDouble(generated=candidate.to_json(), repaired=candidate.to_json())
    Architect(llm=llm, two_stage=True, repair=False).design(instruction)
    assert llm.calls == ["generate"]
    assert llm.system_prompts == [COMPARISON_SYSTEM]


@pytest.mark.parametrize(
    ("availability_type", "legacy_multi_az", "status"),
    [
        ("ZONAL", None, "violated"),
        ("zonal", True, "violated"),
        ("REGIONAL", None, "unknown"),
        ("regional", False, "unknown"),
        (None, False, "violated"),
        (None, True, "unknown"),
        (None, None, "unknown"),
    ],
)
def test_cloud_sql_availability_prefers_the_explicit_mode(availability_type, legacy_multi_az, status):
    config = {"availability_type": availability_type, "tier": "db-f1-micro"}
    if legacy_multi_az is not None:
        config["multi_az"] = legacy_multi_az
    spec = ArchSpec(
        name="Google database",
        provider="gcp",
        region="us-central1",
        constraints=Constraints(availability=99.99),
        components=[
            Component(
                id="db",
                provider="gcp",
                service="cloud_sql",
                label="DB",
                config=config,
            ),
        ],
    )
    result = _requirements(assess_design(spec, DesignOptions(provider="gcp")))["availability"]
    assert result["status"] == status
    if status == "violated":
        assert "single-zone" in result["reason"]


@pytest.mark.parametrize(("protocol", "accepted"), [("HTTPS", True), ("HTTP", False)])
def test_repair_checks_parallel_links_without_reclassifying_an_existing_blocker(monkeypatch, protocol, accepted):
    base = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    base.connections = [
        Connection(
            source="web",
            target="db",
            protocol="HTTP",
            port=8080,
            label="API",
            kind="sync_request",
            estimated_monthly_gb=0,
        ),
    ]
    repair = base.model_copy(deep=True)
    repair.name = "Added secure events"
    repair.connections.append(
        Connection(
            source="web",
            target="db",
            protocol=protocol,
            port=8080,
            label="Events",
            kind="async_event",
            estimated_monthly_gb=0,
        )
    )
    monkeypatch.setattr("cloudwright.designer._match_template_for_design", lambda *_: None)
    llm = ModelDouble(generated=base.to_json(), repaired=repair.to_json())
    result = Architect(llm=llm, two_stage=False, max_repair_iters=1).design(
        GENERATED_DESCRIPTION, Constraints(compliance=["hipaa"])
    )
    assert result.name == (repair.name if accepted else base.name)
    links = [(edge.label, edge.protocol) for edge in result.connections if (edge.source, edge.target) == ("web", "db")]
    assert links == ([("API", "HTTP"), ("Events", "HTTPS")] if accepted else [("API", "HTTP")])
    assert result.metadata["critique"]["repair_iterations"] == 1


def test_repair_accepts_a_parallel_display_label_change(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    original.connections = [
        Connection(
            source="web",
            target="db",
            protocol=protocol,
            port=8080,
            label=label,
            kind="sync_request",
            estimated_monthly_gb=0,
        )
        for protocol, label in [("HTTP", "API"), ("HTTPS", "Events")]
    ]
    repair = original.model_copy(deep=True)
    repair.name = "Renamed API connection"
    repair.connections[0].label = "API main route"
    monkeypatch.setattr("cloudwright.designer._match_template_for_design", lambda *_: None)
    llm = ModelDouble(generated=original.to_json(), repaired=repair.to_json())

    result = Architect(llm=llm, two_stage=False, max_repair_iters=1).design(
        GENERATED_DESCRIPTION, Constraints(compliance=["hipaa"])
    )
    assert result.name == repair.name
    assert any(edge.label == "API main route" and edge.protocol == "HTTP" for edge in result.connections)


@pytest.mark.parametrize("two_stage", [False, True])
def test_caller_profile_governs_model_postprocessing(two_stage, monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    payload = original.model_dump()
    payload["workload_profile"] = "sandbox"
    for component in payload["components"]:
        if component["id"] == "db":
            component["config"]["encryption"] = False
    encoded = json.dumps(payload)
    llm = ModelDouble(generated="Choose regional topology" if two_stage else encoded, repaired=encoded)
    monkeypatch.setattr("cloudwright.designer._match_template_for_design", lambda *_: None)

    result = Architect(llm=llm, repair=False, two_stage=two_stage).design(
        GENERATED_DESCRIPTION,
        constraints=Constraints(budget_monthly=500.25, availability=99.95, data_residency=["eu-west-1"]),
        workload_profile="large",
    )
    database = next(component for component in result.components if component.id == "db")
    assert database.config["encryption"] is True
    assert result.metadata["design_pricing"]["workload_profile"] == "large"
    assert "$500.25" in llm.system_prompts[0]
    assert "target availability: 99.95%" in llm.system_prompts[0]
    assert "eu-west-1" in llm.user_prompts[0]
    assert all("eu-west-1" not in prompt for prompt in llm.system_prompts)


def test_accepted_repair_cannot_replace_the_caller_workload_with_model_metadata(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    repaired = original.model_dump()
    repaired["name"] = "Accepted repair"
    repaired["workload_profile"] = "sandbox"
    repaired["metadata"]["workload_profile"] = "sandbox"
    for component in repaired["components"]:
        if component["id"] == "db":
            component["config"]["encryption"] = False
    reports = iter(
        [
            CritiqueReport(40, "F", [CritiqueFinding("high", "linter", "fixture", "Before")]),
            CritiqueReport(80, "B", []),
        ]
    )
    monkeypatch.setattr("cloudwright.critique.critique", lambda *_args, **_kwargs: next(reports))
    monkeypatch.setattr("cloudwright.designer._match_template_for_design", lambda *_: None)
    llm = ModelDouble(generated=original.to_json(), repaired=json.dumps(repaired))

    result = Architect(llm=llm, two_stage=False).design(GENERATED_DESCRIPTION, workload_profile="large")
    assert result.name == "Accepted repair"
    assert result.metadata["critique"]["repair_iterations"] == 1
    assert result.metadata["design_pricing"]["workload_profile"] == "large"
    assert next(component for component in result.components if component.id == "db").config["encryption"] is True


def test_a_blank_framework_selects_no_policy():
    design = _small_design().model_copy(update={"constraints": Constraints(compliance=[" "])})
    spec = assess_design(design, DesignOptions())
    policy = next(item for item in spec.metadata["requirements"] if item["name"] == "policy")
    assert (policy["status"], policy["reason"]) == ("unknown", "No compliance framework was selected.")


@pytest.mark.parametrize(
    ("tier", "profile", "expected"),
    [
        ("reserved_3yr", None, ("reserved_3yr", None)),
        (None, "large", ("reserved_1yr", "large")),
        (None, None, ("reserved_1yr", "small")),
    ],
)
def test_the_latest_price_decides_the_rate_and_the_workload(tier, profile, expected):
    from cloudwright.design_constraints import saved_design_options

    quote = CostEstimate(monthly_total=5, pricing_tier=tier, workload_profile=profile)
    saved = {"design_pricing": {"pricing_tier": "reserved_1yr", "workload_profile": "small"}}
    options = saved_design_options(ArchSpec(name="Shop", cost_estimate=quote, metadata=saved))
    assert (options.pricing_tier, options.workload_profile) == expected
