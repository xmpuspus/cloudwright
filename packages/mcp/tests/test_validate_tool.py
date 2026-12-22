from __future__ import annotations

import cloudwright_mcp.tools.validate as mod
import pytest
from cloudwright.spec import ArchSpec, Component


@pytest.fixture
def validate(register_tools):
    part = Component(id="db", service="rds", provider="aws", label="DB")
    spec = ArchSpec(name="One database", provider="aws", region="us-east-1", components=[part])
    tool = register_tools(mod)["validate_compliance"]
    return lambda frameworks: tool(spec_json=spec.model_dump(exclude_none=True), frameworks=frameworks)


def test_each_spelling_of_a_covered_framework_runs_its_checks(validate):
    assert [row["framework"] for row in validate(["SOC-2", "PCI", "hipaa"])] == ["HIPAA", "PCI-DSS", "SOC 2"]


@pytest.mark.parametrize("frameworks", [["iso27001"], ["hipaa", "iso27001"]])
def test_a_framework_without_checks_is_refused_in_place_of_an_empty_answer(validate, frameworks):
    with pytest.raises(ValueError) as refused:
        validate(frameworks)
    assert str(refused.value) == (
        'Cloudwright has no checks for "ISO27001", so nothing ran. '
        "Use one or more of these: HIPAA, PCI-DSS, SOC2, FedRAMP, GDPR."
    )
