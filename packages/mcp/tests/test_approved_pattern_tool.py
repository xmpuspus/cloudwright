from __future__ import annotations

import pytest
from cloudwright.pattern_hub import FinosPatternHub, PatternUnavailable, workshop_pattern
from cloudwright.pattern_store import PatternStore
from cloudwright_mcp.server import create_server


@pytest.mark.asyncio
async def test_mcp_lookup_reports_local_pin_and_offline_refresh_without_raw_contents(tmp_path, monkeypatch):
    path = tmp_path / "pattern.db"
    store = PatternStore(path)
    asset = workshop_pattern()
    store.initialize_project("retail", "owner")
    store.grant("retail", "owner", "reader", "reviewer")
    store.initialize_project("platform", "another-owner")
    store.approve("retail", "owner", "conference", asset, asset.approved_pattern.digest)
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_DB", str(path))
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "retail")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_ACTOR", "reader")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_NAME", "conference")

    server = create_server({"patterns"})
    (tool,) = await server.list_tools()
    assert tool.name == "get_approved_pattern" and tool.annotations.readOnlyHint
    local = await server.call_tool(tool.name, {"version": "1.0.0"})
    assert not local.isError
    assert local.structuredContent["pattern"]["refresh_status"] == "local_pinned"
    assert local.structuredContent["pattern"]["digest"] == asset.approved_pattern.digest
    assert "approved_pattern" not in local.structuredContent["pattern"]

    def offline(*_):
        raise PatternUnavailable("synthetic network outage")

    monkeypatch.setattr(FinosPatternHub, "fetch", offline)
    refresh = await server.call_tool(tool.name, {"refresh": True})
    assert not refresh.isError and refresh.structuredContent["pattern"]["refresh_status"] == "offline_pinned"
    assert refresh.structuredContent["pattern"]["digest"] == asset.approved_pattern.digest
    wrong_version = await server.call_tool(tool.name, {"version": "9.0.0"})
    assert wrong_version.isError and wrong_version.structuredContent is None
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "platform")
    wrong_project = await server.call_tool(tool.name, {})
    assert wrong_project.isError and wrong_project.structuredContent is None
