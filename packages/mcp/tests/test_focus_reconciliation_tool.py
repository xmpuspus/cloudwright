from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from cloudwright.reconciliation import ReconciliationRequest, reconcile_aws_focus
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FIXTURES = Path(__file__).resolve().parents[3] / "examples/finops-reconciliation"


def test_cost_group_lists_and_reconciles_actuals_over_stdio():
    mapping = json.loads((FIXTURES / "aws-mapping.json").read_text())
    source = (FIXTURES / "aws-four.csv").read_text()
    expected = reconcile_aws_focus([source], ReconciliationRequest.model_validate(mapping)).model_dump(mode="json")

    async def run():
        arguments = {"mapping": mapping, "csv_sources": [source]}
        env = dict(os.environ)
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            env.pop(key, None)
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "cloudwright_cli", "mcp", "--tools", "cost"], env=env
        )
        async with asyncio.timeout(30), stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "compare_provider_costs",
                "compare_inference_costs",
                "estimate_cost",
                "reconcile_aws_focus",
            }
            result = await session.call_tool("reconcile_aws_focus", arguments=arguments)
            assert not result.isError
            assert result.structuredContent == expected
            assert mapping["scope"]["billing_account_id"] not in str(result)
            duplicate = await session.call_tool(
                "reconcile_aws_focus", arguments={**arguments, "csv_sources": [source, source]}
            )
            assert duplicate.isError and "Duplicate" in duplicate.content[0].text

    asyncio.run(run())
