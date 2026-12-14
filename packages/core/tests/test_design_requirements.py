from __future__ import annotations

import json
from pathlib import Path

import pytest
from cloudwright.cost import CostEngine
from cloudwright.critique import CritiqueFinding, CritiqueReport
from cloudwright.designer import Architect
from cloudwright.parsing import _parse_arch_spec
from cloudwright.spec import ArchSpec, Constraints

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

    def generate(self, messages, system, max_tokens):
        self.calls.append("generate")
        assert self.generated is not None
        return self.generated, {}

    def generate_fast(self, messages, system, max_tokens):
        self.calls.append("generate_fast")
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


def test_equal_finding_count_repair_cannot_drop_known_pricing(monkeypatch):
    original = ArchSpec.from_file(FIXTURES / "base.yaml")
    components = [
        node.model_copy(update={"service": "unpriced_example"}) if node.id == "web" else node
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


def test_explicit_zero_and_passing_controls_allow_a_known_budget_pass():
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
    assert _requirements(spec)["policy"]["status"] == "met"
