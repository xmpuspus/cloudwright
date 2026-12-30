from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from cloudwright.inference_cost import InferenceRequest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPOSITORY = Path(__file__).resolve().parents[3]


def test_inference_cost_tool_replays_both_scenarios_over_stdio():
    examples = REPOSITORY / "examples/inference"
    measurement_path = REPOSITORY / "packages/core/tests/fixtures/inference/h200-server.json"
    scenarios = [
        {"comparison": json.loads((examples / "synthetic.json").read_text())},
        {
            "comparison": json.loads((examples / "h200-reference.json").read_text()),
            "measurement": {
                "source": "MLPerf v6.1 H200 Llama 3.1-8B Server",
                "summary": json.loads(measurement_path.read_text()),
                "max_in_flight_per_replica": 500,
            },
        },
    ]

    async def exercise():
        env = dict(os.environ, PYTHON_DOTENV_DISABLED="1")
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
            env.pop(key, None)
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "cloudwright_cli", "mcp", "--tools", "cost"], env=env
        )
        async with asyncio.timeout(30), stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            assert "compare_inference_costs" in {tool.name for tool in (await session.list_tools()).tools}
            for scenario in scenarios:
                result = await session.call_tool("compare_inference_costs", arguments={"request": scenario})
                assert not result.isError
                assert result.structuredContent == {
                    "inference": InferenceRequest.model_validate(scenario).evaluate().model_dump(mode="json")
                }
            scenarios[1]["measurement"]["summary"]["n_samples_failed"] = 1
            invalid = await session.call_tool("compare_inference_costs", arguments={"request": scenarios[1]})
            assert invalid.isError

    asyncio.run(exercise())
