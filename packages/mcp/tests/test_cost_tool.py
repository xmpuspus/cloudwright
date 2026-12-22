from __future__ import annotations

import pytest
from cloudwright.spec import ArchSpec, Component


@pytest.mark.parametrize(
    ("service", "config", "reason"),
    [
        ("gke", {"node_count": 1.5}, "GKE node count must be a non-negative integer."),
        ("cloud_sql", {"storage_gb": 5}, "Cloud SQL storage must be zero or a whole number of at least 10 GB."),
        ("cloud_sql", {"availability_type": "GLOBAL"}, "Cloud SQL availability_type must be ZONAL or REGIONAL."),
        ("cloud_storage", {"storage_gb": "abc"}, "Pricing quantities must be finite and non-negative."),
        ("cloud_run", {"count": None}, "Pricing quantities must be finite and non-negative."),
    ],
)
@pytest.mark.parametrize("tool", ["estimate_cost", "compare_provider_costs"])
def test_estimate_cost_says_which_value_the_exporters_refuse(register_tools, tool, service, config, reason):
    import cloudwright_mcp.tools.cost as mod

    part = Component(id="part", service=service, provider="gcp", label="Part", config=config)
    spec = ArchSpec(name="Refused value", provider="gcp", region="us-central1", components=[part])

    with pytest.raises(ValueError) as refused:
        arguments = {"providers": ["aws"]} if tool == "compare_provider_costs" else {}
        register_tools(mod)[tool](spec_json=spec.model_dump(exclude_none=True), **arguments)

    assert str(refused.value) == reason
