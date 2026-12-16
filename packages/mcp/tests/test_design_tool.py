from types import SimpleNamespace

import pytest
from cloudwright.spec import ArchSpec
from cloudwright_mcp.tools import design
from mcp.server.fastmcp import FastMCP


@pytest.mark.parametrize("provider", ["gcp", "GCP"])
def test_mcp_design_uses_the_selected_providers_default_region(register_tools, monkeypatch, provider):
    def generate(description, *, constraints, provider):
        assert provider == "gcp"
        assert constraints.regions == ["us-central1"]
        return ArchSpec(
            name="Example",
            provider=provider,
            region=constraints.regions[0],
            metadata={"requirements": []},
        )

    monkeypatch.setattr("cloudwright.architect.Architect", lambda: SimpleNamespace(design=generate))
    tool = register_tools(design)["design_architecture"]
    result = tool(description="Design an example", provider=provider)
    assert result["region"] == "us-central1"
    assert "cost_estimate" not in result


def test_mcp_migration_does_not_inherit_aws_when_provider_is_omitted(register_tools, monkeypatch):
    def generate(description, *, constraints, provider):
        assert provider is None
        assert constraints.regions == []
        return ArchSpec(name="Migration", provider="gcp", region="us-central1", metadata={"requirements": []})

    monkeypatch.setattr("cloudwright.architect.Architect", lambda: SimpleNamespace(design=generate))
    tool = register_tools(design)["design_architecture"]
    assert tool(description="Migrate our EC2 workload to GCP")["provider"] == "gcp"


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
