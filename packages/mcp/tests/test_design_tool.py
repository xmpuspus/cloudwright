import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cloudwright.cost import MAX_COMPARISON_PROVIDERS
from cloudwright.spec import ArchSpec
from cloudwright_mcp.tools import design
from mcp.server.fastmcp import FastMCP


def test_mcp_design_provider_allows_explicit_null_in_tool_schema():
    server = FastMCP("fixture")
    design.register(server)
    (tool,) = [tool for tool in asyncio.run(server.list_tools()) if tool.name == "design_architecture"]
    assert "provider" not in tool.inputSchema["required"]
    provider = tool.inputSchema["properties"]["provider"]
    assert provider["default"] is None
    assert {choice["type"] for choice in provider["anyOf"]} == {"string", "null"}


def test_mcp_design_uses_a_shipped_template_before_resolving_a_provider(register_tools):
    tool = register_tools(design)["design_architecture"]
    with patch("cloudwright.designer.get_llm", side_effect=RuntimeError("No LLM provider configured")) as provider:
        result = tool(description="AWS three-tier 3-tier web app with RDS and ALB")
    assert result["metadata"]["template_name"] == "3-Tier Web Application (AWS)"
    assert result["region"] == "us-east-1"
    assert result["cost_estimate"]["monthly_total"] > 0
    provider.assert_not_called()


def test_mcp_design_checks_the_requested_availability(register_tools):
    tool = register_tools(design)["design_architecture"]
    result = tool(description="AWS three-tier 3-tier web app with RDS and ALB", availability=99.99)
    results = {item["name"]: item for item in result["metadata"]["requirements"]}
    assert results["availability"]["limit"] == pytest.approx(0.9999)


@pytest.mark.parametrize("provider", ["gcp", "GCP"])
@pytest.mark.parametrize("region", [None, "europe-west1"])
def test_mcp_design_only_constrains_an_explicit_region(register_tools, monkeypatch, provider, region):
    def generate(description, *, constraints, provider):
        assert provider == "gcp"
        assert constraints.regions == ([region] if region else [])
        return ArchSpec(
            name="Example",
            provider=provider,
            region="europe-west1",
            metadata={"requirements": []},
        )

    monkeypatch.setattr("cloudwright.architect.Architect", lambda **_: SimpleNamespace(design=generate))
    tool = register_tools(design)["design_architecture"]
    result = tool(description="Design an example", provider=provider, region=region)
    assert result["region"] == "europe-west1"
    assert "cost_estimate" not in result


def test_mcp_migration_does_not_inherit_aws_when_provider_is_omitted(register_tools, monkeypatch):
    def generate(description, *, constraints, provider):
        assert provider is None
        assert constraints.regions == []
        return ArchSpec(name="Migration", provider="gcp", region="us-central1", metadata={"requirements": []})

    monkeypatch.setattr("cloudwright.architect.Architect", lambda **_: SimpleNamespace(design=generate))
    tool = register_tools(design)["design_architecture"]
    assert tool(description="Migrate our EC2 workload to GCP")["provider"] == "gcp"


def test_mcp_compare_withholds_an_incomplete_total_without_a_model(register_tools, monkeypatch):
    def no_model(*args, **kwargs):
        raise AssertionError("compare_providers built a model client")

    monkeypatch.setattr("cloudwright.designer.get_llm", no_model)
    spec = {
        "name": "Example",
        "provider": "aws",
        "region": "us-east-1",
        "components": [{"id": "web", "service": "ec2", "provider": "aws", "label": "Web", "config": {}}],
    }
    spec["components"].append({"id": "odd", "service": "unpriced_example", "provider": "aws", "label": "Odd"})
    tool = register_tools(design)["compare_providers"]
    [partial] = tool(spec_json=spec, providers=["gcp"])
    [strict] = tool(spec_json=spec, providers=["gcp"], require_known=True)
    assert partial["monthly_total"] > 0
    assert strict["monthly_total"] is None


def test_mcp_compare_schema_names_the_providers_and_a_limit():
    server = FastMCP("fixture")
    design.register(server)
    tool = next(tool for tool in asyncio.run(server.list_tools()) if tool.name == "compare_providers")
    providers = tool.inputSchema["properties"]["providers"]
    assert providers["maxItems"] == MAX_COMPARISON_PROVIDERS
    assert set(providers["items"]["enum"]) == {"aws", "gcp", "azure", "databricks"}


@pytest.mark.asyncio
async def test_mcp_design_schema_allows_omitting_or_nulling_the_region():
    server = FastMCP("design-test")
    design.register(server)
    tool = next(tool for tool in await server.list_tools() if tool.name == "design_architecture")
    schema = tool.inputSchema
    region = schema["properties"]["region"]
    assert "region" not in schema["required"]
    assert "default" in region and region["default"] is None
    assert {option["type"] for option in region["anyOf"]} == {"string", "null"}
