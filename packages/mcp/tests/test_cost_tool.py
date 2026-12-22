from __future__ import annotations

import pytest
from cloudwright.spec import ArchSpec, Component

QUANTITY = "Pricing quantities must be finite and non-negative. Check {} of part."


def _spec(service, config):
    part = Component(id="part", service=service, provider="gcp", label="Part", config=config)
    return ArchSpec(name="One part", provider="gcp", region="us-central1", components=[part])


@pytest.mark.parametrize(
    ("service", "config", "reason"),
    [
        ("gke", {"node_count": 1.5}, "GKE node count must be a non-negative integer."),
        ("cloud_sql", {"storage_gb": 10.5}, "Cloud SQL storage must be zero or a whole number of GB."),
        ("cloud_sql", {"availability_type": "GLOBAL"}, "Cloud SQL availability_type must be ZONAL or REGIONAL."),
        ("cloud_storage", {"storage_gb": "abc"}, QUANTITY.format("storage_gb")),
        ("cloud_run", {"min_instances": -1}, QUANTITY.format("min_instances")),
    ],
)
@pytest.mark.parametrize("tool", ["estimate_cost", "compare_provider_costs"])
def test_estimate_cost_says_which_value_the_exporters_refuse(register_tools, tool, service, config, reason):
    import cloudwright_mcp.tools.cost as mod

    with pytest.raises(ValueError) as refused:
        arguments = {"providers": ["aws"]} if tool == "compare_provider_costs" else {}
        register_tools(mod)[tool](spec_json=_spec(service, config).model_dump(exclude_none=True), **arguments)

    assert str(refused.value) == reason


def test_estimate_cost_can_leave_a_part_without_a_price_out_of_the_total(register_tools):
    import cloudwright_mcp.tools.cost as mod

    estimate = register_tools(mod)["estimate_cost"]
    spec = _spec("made_up", {}).model_dump(exclude_none=True)

    placeholder = estimate(spec_json=spec)
    assert placeholder["monthly_total"] > 0
    assert placeholder["breakdown"][0]["confidence"] == "low"

    known = estimate(spec_json=spec, require_known=True)
    assert known["monthly_total"] == 0
    assert known["unpriced_components"] == ["part"]


def test_a_comparison_can_leave_an_incomplete_total_unknown(register_tools):
    import cloudwright_mcp.tools.cost as mod

    compare = register_tools(mod)["compare_provider_costs"]
    spec = _spec("made_up", {}).model_dump(exclude_none=True)
    [permissive] = compare(spec_json=spec, providers=["aws"])
    [known] = compare(spec_json=spec, providers=["aws"], require_known=True)
    assert permissive["monthly_total"] > 0
    assert known["monthly_total"] is None and not known["total_complete"]


@pytest.mark.parametrize(("module", "tool"), [("cost", "compare_provider_costs"), ("design", "compare_providers")])
@pytest.mark.parametrize("providers", [["gcp"] * 17, ["other"]])
def test_a_comparison_refuses_a_long_list_and_an_unknown_provider(module, tool, providers):
    import asyncio
    import importlib

    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    server = FastMCP("test")
    importlib.import_module(f"cloudwright_mcp.tools.{module}").register(server)
    arguments = {"spec_json": _spec("cloud_storage", {}).model_dump(exclude_none=True), "providers": providers}
    # The name of the tool is in each error, so look for the refused argument.
    with pytest.raises(ToolError, match=r"validation error[\s\S]*\nproviders"):
        asyncio.run(server.call_tool(tool, arguments))
