from __future__ import annotations

from copy import deepcopy
from inspect import signature

import pytest
from cloudwright_mcp import review_app
from cloudwright_mcp.server import create_server

BASE = {
    "name": "Embedded review",
    "provider": "aws",
    "region": "us-east-1",
    "components": [
        {"id": "web", "service": "ec2", "provider": "aws", "label": "Web", "tier": 2},
        {"id": "db", "service": "rds", "provider": "aws", "label": "<script>unsafe()</script>", "tier": 3},
    ],
    "connections": [
        {"source": "web", "target": "db", "protocol": "TCP", "port": 5432, "estimated_monthly_gb": 0},
        {"source": "web", "target": "db", "protocol": "TCP", "port": 5432, "estimated_monthly_gb": 0},
    ],
}


@pytest.mark.asyncio
async def test_resource_discovery_and_offline_review_are_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_SESSION_DIR", str(tmp_path))
    server = create_server({"review"})
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == {"review_architecture", "review_change"}
    linked = tools["review_change"]
    assert linked.annotations.readOnlyHint is True
    assert linked.annotations.openWorldHint is False
    catalog = await server.list_resources()
    if "meta" in signature(server.resource).parameters:
        assert linked.meta["ui"]["resourceUri"] == review_app.RESOURCE_URI
        assert len(catalog) == 1 and str(catalog[0].uri) == review_app.RESOURCE_URI
        (asset,) = await server.read_resource(review_app.RESOURCE_URI)
        assert asset.mime_type == review_app.RESOURCE_MIME_TYPE
        assert asset.meta["ui"]["csp"]["connectDomains"] == []
        assert "default-src 'none'" in asset.content and "<script>unsafe()" not in asset.content
        assert ".innerHTML" not in asset.content and "fetch(" not in asset.content
    else:
        assert linked.meta is None and catalog == []

    head = deepcopy(BASE)
    head["components"][0]["config"] = {"count": 4}
    result = await server.call_tool("review_change", {"base": BASE, "head": head})
    assert not result.isError
    data = result.structuredContent
    diagram = data["diagram"]
    assert diagram["revision"] == data["review"]["head"]["spec_hash"]
    assert [node["id"] for node in diagram["nodes"]] == ["web", "db"]
    assert {edge["estimated_monthly_gb"] for edge in diagram["edges"]} == {0}
    assert len({edge["id"] for edge in diagram["edges"]}) == 2
    assert "Policy:" in result.content[0].text and "Changed IDs: web" in result.content[0].text


@pytest.mark.asyncio
async def test_resource_restricted_to_review_group():
    server = create_server({"cost"})
    assert await server.list_resources() == []
    assert all(tool.name != "review_change" for tool in await server.list_tools())
    with pytest.raises(ValueError, match="Unknown resource"):
        await server.read_resource(review_app.RESOURCE_URI)


@pytest.mark.asyncio
async def test_missing_package_asset_recovers_with_text_and_graph(tmp_path, monkeypatch):
    monkeypatch.setattr(review_app, "files", lambda _: tmp_path)
    server = create_server({"review"})
    linked = next(tool for tool in await server.list_tools() if tool.name == "review_change")
    assert linked.meta is None
    assert await server.list_resources() == []
    valid = await server.call_tool("review_change", {"head": BASE})
    assert "Baseline unavailable" in valid.content[0].text
    assert valid.structuredContent["diagram"]["nodes"]
    invalid = await server.call_tool("review_change", {"head": {"components": ["invalid"]}})
    assert invalid.isError and invalid.content[0].text == "Invalid head design: check name."
