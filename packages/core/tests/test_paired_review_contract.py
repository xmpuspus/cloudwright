"""Exercise pricing and design assumptions shared by paired reviews."""

import json
from unittest.mock import Mock

import pytest
from cloudwright.catalog import Catalog
from cloudwright.catalog.formula import default_managed_price
from cloudwright.cost import CostEngine
from cloudwright.designer import Architect
from cloudwright.edits import Edit
from cloudwright.parsing import _parse_arch_spec, _post_validate
from cloudwright.policy import PolicyEngine, PolicyRule
from cloudwright.registry import ServiceRegistry
from cloudwright.spec import ArchSpec, Component, Connection, Constraints, CostEstimate


def component(component_id, service, provider, **config):
    return Component(id=component_id, label=component_id, service=service, provider=provider, config=config)


def test_gke_static_fallback_counts_the_node_pool_once():
    assert default_managed_price("gke", {"initial_node_count": 3, "count": 3}) == default_managed_price(
        "gke", {"initial_node_count": 3}
    )


def test_direct_catalog_cloud_sql_rejects_non_deployable_storage():
    valid = {"tier": "db-f1-micro", "storage_gb": 20}
    catalog = Catalog()
    assert catalog.get_service_pricing_with_match("cloud_sql", "gcp", valid, require_known_sku=True)[0] is not None
    with pytest.raises(ValueError, match="Cloud SQL storage"):
        catalog.get_service_pricing_with_match("cloud_sql", "gcp", {**valid, "storage_gb": 9.5}, require_known_sku=True)


def test_catalog_gke_hourly_formula_uses_node_pool_size():
    engine = CostEngine()

    def amount(count):
        spec = ArchSpec(
            name="Cluster",
            provider="gcp",
            region="us-central1",
            components=[component("cluster", "gke", "gcp", initial_node_count=count, price_per_hour=0.25)],
        )
        return engine.estimate(spec, require_known=True).monthly_total

    assert amount(3) == pytest.approx(amount(1) * 3)


def test_strict_quote_omits_a_custom_hourly_service_without_a_rate(tmp_path):
    (tmp_path / "compute.yaml").write_text(
        "category: compute\nservices:\n  aws:\n    local_batch_fixture:\n      pricing_formula: per_hour\n"
    )
    spec = ArchSpec(name="Batch", provider="aws", components=[component("batch", "local_batch_fixture", "aws")])
    engine = CostEngine(registry=ServiceRegistry(tmp_path))
    assert engine.estimate(spec, require_known=True).unpriced_components == ["batch"]
    assert engine.estimate(spec).monthly_total == pytest.approx(10.0)


def test_intra_cloud_egress_uses_effective_provider_aliases():
    aws_config = {"instance_type": "t3.medium"}
    spec = ArchSpec(
        name="Network",
        provider="aws",
        components=[component("a", "s3", "aws", storage_gb=20), component("b", "ec2", "aws", **aws_config)],
        connections=[Connection(source="a", target="b", estimated_monthly_gb=100)],
    )
    engine = CostEngine()
    expected = engine.estimate(spec).data_transfer_monthly
    assert expected > 0
    spec.components[0].provider = "AWS"
    spec.components[1].provider = ""
    assert engine.estimate(spec).data_transfer_monthly == expected


def test_parked_vm_line_explains_the_zero_charge():
    spec = ArchSpec(name="Parked VM", components=[component("vm", "ec2", "aws", instance_type="t3.medium", count=0)])
    [row] = CostEngine().estimate(spec).breakdown
    assert row.monthly == 0 and "0 replicas" in row.notes


def test_first_person_import_routes_to_import_mode():
    assert Architect._select_system_prompt("I need to import a network diagram") == Architect._select_system_prompt(
        "Import a network diagram"
    )
    assert Architect._select_system_prompt("Import a network diagram") != Architect._select_system_prompt(
        "Design a network diagram"
    )


@pytest.mark.parametrize("two_stage", [False, True])
def test_modify_projection_and_retry_keep_the_request_field_instruction(two_stage):
    spec = ArchSpec(name="Network", components=[component("vm", "ec2", "aws")])
    usage = {"input_tokens": 1, "output_tokens": 1}
    response = spec.model_dump_json()
    client = Mock()
    client.model_name = "local-fixture"
    client.pricing = {"input": 0.0, "output": 0.0}
    if two_stage:
        client.generate.return_value = ("Resize the VM.", usage)
        client.generate_fast.side_effect = [("invalid JSON", usage), (response, usage)]
    else:
        client.generate_fast.return_value = ("invalid JSON", usage)
        client.generate.return_value = (response, usage)
    architect = Architect(llm=client)
    edit = Edit(spec, "Resize the VM.")
    payload = {"architecture": json.loads(response), "request": edit.instruction}
    if two_stage:
        architect._modify_two_stage(edit, payload)
        instructions = [call.args[1] for call in client.generate_fast.call_args_list]
    else:
        architect._modify_single_shot(edit, payload, simple=True)
        instructions = [client.generate_fast.call_args.args[1], client.generate.call_args.args[1]]
    assert len(instructions) == 2 and instructions[0] == instructions[1]
    assert all("JSON request field" in frame for frame in instructions)


def test_database_profile_supplies_storage_when_the_design_omits_it():
    spec = _parse_arch_spec(
        {"name": "Database", "provider": "aws", "components": [{"id": "db", "label": "DB", "service": "rds"}]},
        None,
        workload_profile="small",
    )
    assert "storage_gb" not in spec.components[0].config
    estimate = CostEngine().estimate(spec, workload_profile="small")
    assert "50GB storage" in estimate.breakdown[0].notes


def test_saved_positive_quote_warns_against_a_zero_budget(caplog):
    spec = ArchSpec(name="Budget", cost_estimate=CostEstimate(monthly_total=1.0))
    _post_validate(spec, Constraints(budget_monthly=0))
    assert "exceeds budget limit of $0.00" in caplog.text


def test_unbounded_monthly_budget_does_not_pass_policy():
    spec = ArchSpec(name="Budget")
    policy = PolicyRule(name="Budget", check="budget_monthly", severity="deny", value=float("inf"))
    result = PolicyEngine().evaluate(spec, [policy], CostEstimate(monthly_total=100))
    assert result.deny_count == 1
    assert "finite and non-negative" in result.results[0].message
