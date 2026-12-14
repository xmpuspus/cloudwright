"""Exercise Cloudwright's paired review from an installed release environment."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

SOURCE = Path(__file__).resolve().parents[1]
FIXTURES = SOURCE / "examples" / "change-review"
CLI = Path(sys.executable).with_name("cloudwright")
PACKAGES = ("cloudwright-ai", "cloudwright-ai-cli", "cloudwright-ai-web", "cloudwright-ai-mcp")


@dataclass(frozen=True)
class ReviewCase:
    base: str
    head: str
    introduced_blocker: bool = False

    def cli_args(self) -> list[str]:
        return [str(FIXTURES / f"{name}.yaml") for name in (self.base, self.head)]

    def request(self) -> dict:
        from cloudwright import ArchSpec

        base, head = (ArchSpec.from_file(Path(path)).model_dump(mode="json") for path in self.cli_args())
        return {"base": base, "head": head, "compliance": ["soc2"]}


CASES = (
    ReviewCase("base", "head-saved"),
    ReviewCase("base", "head-fresh"),
    ReviewCase("with-controls", "with-controls"),
    ReviewCase("with-controls", "with-logging", introduced_blocker=True),
    ReviewCase("with-logging", "with-controls"),
    ReviewCase("with-logging", "base", introduced_blocker=True),
)


def cli_json(args: list[str], expected_exit: int) -> dict:
    result = subprocess.run(
        [str(CLI), "--json", *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == expected_exit, (args, result.returncode, result.stdout, result.stderr)
    assert "\x1b[" not in result.stdout, "Machine output includes ANSI styling"
    return json.loads(result.stdout)


def check_cli() -> list[dict]:
    for fixture, expected in (("base", 575.59), ("head-saved", 715.75), ("head-fresh", 715.75)):
        output = cli_json(["cost", str(FIXTURES / f"{fixture}.yaml")], expected_exit=0)
        assert output["data"]["estimate"]["monthly_total"] == expected, (fixture, output)

    reports = []
    for case in CASES:
        command = ["check", *case.cli_args(), "--compliance", "soc2"]
        advisory = cli_json(command, expected_exit=0)
        assert advisory["data"]["review"], case
        reports.append(advisory["data"]["review"])
        enforced = cli_json(
            [*command, "--require", "no-introduced-blockers"],
            expected_exit=int(case.introduced_blocker),
        )
        assert enforced["data"]["review"], case

    baseline = CASES[0].cli_args()
    missing = cli_json(["check", *baseline, "--require", "preview"], expected_exit=1)
    assert missing["data"]["review"]
    with TemporaryDirectory() as scratch:
        broken = Path(scratch) / "bad.yaml"
        broken.write_text("components: [", encoding="utf-8")
        invalid = cli_json(["check", baseline[0], str(broken)], expected_exit=2)
        assert invalid["error"]["code"], "Invalid input lacked a machine-readable error code"
    return reports


def stable_fields(report: dict) -> dict:
    return {field: value for field, value in report.items() if field != "generated_at"}


def check_http(reports: list[dict]) -> None:
    from cloudwright_web.app import app

    with TestClient(app) as client:
        for case, expected in zip(CASES, reports, strict=True):
            response = client.post("/api/review/change", json=case.request())
            assert response.status_code == 200, (case, response.status_code, response.text)
            assert stable_fields(response.json()["review"]) == stable_fields(expected), case
        bad = client.post("/api/review/change", json={"base": {}, "head": {}})
        assert 400 <= bad.status_code < 500, bad.status_code


async def check_mcp(reports: list[dict]) -> None:
    async with asyncio.timeout(90):
        await _check_mcp(reports)


async def _check_mcp(reports: list[dict]) -> None:
    full = StdioServerParameters(command=str(CLI), args=["mcp", "--transport", "stdio"])
    async with stdio_client(full) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"review_architecture", "review_change", "plan_infrastructure"} <= names, names
            print("MCP tools", len(names), ", ".join(sorted(names)))

    review = StdioServerParameters(command=str(CLI), args=["mcp", "--transport", "stdio", "--tools", "review"])
    async with stdio_client(review) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"review_architecture", "review_change"} <= names, names
            assert "plan_infrastructure" not in names, names
            for case, expected in zip(CASES, reports, strict=True):
                result = await session.call_tool("review_change", arguments=case.request())
                assert not result.isError, (case, result.content)
                assert result.structuredContent, case
                assert stable_fields(result.structuredContent["review"]) == stable_fields(expected), case
                assert any(isinstance(block, types.TextContent) and block.text.strip() for block in result.content), (
                    case
                )
            bad = await session.call_tool("review_change", arguments={"base": {}, "head": {}})
            assert bad.isError or (bad.structuredContent and bad.structuredContent.get("error")), bad


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    executed = Path.cwd().resolve()
    assert not executed.is_relative_to(SOURCE), "Run with cwd outside the source checkout"
    for package in PACKAGES:
        assert version(package) == args.version, (package, version(package), args.version)
    os.environ.pop("CLOUDWRIGHT_API_KEY", None)
    os.environ.pop("CLOUDWRIGHT_REQUIRE_AUTH", None)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        os.environ.pop(name, None)
    os.environ.update(
        {
            "NO_COLOR": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )

    reports = check_cli()
    check_http(reports)
    asyncio.run(check_mcp(reports))
    destination = os.environ.get("CLOUDWRIGHT_RELEASE_ARTIFACTS")
    if destination:
        output = Path(destination)
        output.mkdir(parents=True, exist_ok=True)
        (output / "paired-review.json").write_text(json.dumps(reports, indent=2) + "\n", encoding="utf-8")
    print(f"Cloudwright {args.version}: six installed CLI, HTTP and stdio review cases matched")


if __name__ == "__main__":
    main()
