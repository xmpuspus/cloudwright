"""Exercise Cloudwright's paired review from an installed release environment."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import timedelta
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from pydantic import AnyUrl
from release_acceptance import CALM_VERSION, MCP_REVIEW_RESOURCE, RELEASE_GROUPS, release_line
from test_release_candidate import offline_env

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


def cli_json(args: list[str], expected_exit: int, extra_env: dict[str, str] | None = None) -> dict:
    result = subprocess.run(
        [str(CLI), "--json", *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=offline_env() | (extra_env or {}),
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


def check_calm_cli() -> dict:
    import yaml

    for command, flags in (
        ("check", ("--require", "--calm-pattern", "--calm-sha256", "--calm-map", "--terraform-plan")),
        ("tui", ("--base", "--require", "--calm-pattern", "--calm-sha256", "--calm-map")),
        ("export", ("--format", "--calm-map")),
    ):
        help_text = subprocess.run(
            [str(CLI), command, "--help"], env=offline_env(), check=True, text=True, capture_output=True, timeout=30
        ).stdout
        flags_found = set(re.findall(r"--[a-z][a-z0-9-]*", help_text))
        assert set(flags) <= flags_found, (command, set(flags) - flags_found)

    base = FIXTURES / "base.yaml"
    common = ["check", str(base), str(base), "--require", "calm-pattern"]
    passing = cli_json(common, 0)["data"]["review"]
    assert passing["decision"] == "satisfied" and passing["calm"]["pattern"]["state"] == "passed"
    assert passing["calm"]["validator_version"] == CALM_VERSION
    assert passing["calm"]["pattern_digest"] == os.environ["CLOUDWRIGHT_CALM_PATTERN_SHA256"]

    with TemporaryDirectory() as scratch:
        directory = Path(scratch)
        spec = yaml.safe_load(base.read_bytes())
        next(edge for edge in spec["connections"] if edge["target"] == "db")["source"] = "alb"
        proposal = directory / "redirect.yaml"
        proposal.write_text(yaml.safe_dump(spec), encoding="utf-8")
        rejected = cli_json(["check", str(base), str(proposal), "--require", "calm-pattern"], 1)["data"]["review"]
        assert rejected["decision"] == "violated"
        assert rejected["calm"]["schema"]["state"] == "passed" and rejected["calm"]["pattern"]["state"] == "failed"
        (edge,) = rejected["calm"]["pattern"]["diagnostics"]
        assert (edge["subject"], edge["expected"], edge["actual"]) == ("database-access", ["web", "db"], ["alb", "db"])

        missing = cli_json(common, 1, {"CLOUDWRIGHT_CALM_BIN": str(directory / "missing-calm")})["data"]["review"]
        assert missing["decision"] == "missing-evidence" and missing["calm"]["schema"]["state"] == "unavailable"
        assert missing["cost"]["delta_monthly"] == 0
    return {
        "validator_version": CALM_VERSION,
        "passing": "satisfied",
        "redirected": "violated",
        "absent": "missing-evidence",
    }


def check_http(reports: list[dict]) -> None:
    from cloudwright_web.app import app

    with TestClient(app) as client:
        for case, expected in zip(CASES, reports, strict=True):
            response = client.post("/api/review/change", json=case.request())
            assert response.status_code == 200, (case, response.status_code, response.text)
            assert stable_fields(response.json()["review"]) == stable_fields(expected), case
        bad = client.post("/api/review/change", json={"base": {}, "head": {}})
        assert 400 <= bad.status_code < 500, bad.status_code


async def check_mcp(reports: list[dict], line: str) -> dict:
    async with asyncio.timeout(180):
        return await _check_mcp(reports, line)


async def _check_mcp(reports: list[dict], line: str) -> dict:
    env = offline_env()
    expected_groups = RELEASE_GROUPS[line]
    expected_names = {name for group in expected_groups.values() for name in group}
    full = StdioServerParameters(command=str(CLI), args=["mcp", "--transport", "stdio"], env=env)
    async with stdio_client(full) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert tools.keys() == expected_names, (
                sorted(tools.keys() - expected_names),
                sorted(expected_names - tools.keys()),
            )
            if line in {"1.13", "1.14", "2.0"}:
                resources = {str(resource.uri): resource for resource in (await session.list_resources()).resources}
                resource = resources[MCP_REVIEW_RESOURCE]
                assert resource.mimeType == "text/html;profile=mcp-app"
                assert tools["review_change"].meta["ui"]["resourceUri"] == MCP_REVIEW_RESOURCE
                (page,) = (await session.read_resource(AnyUrl(MCP_REVIEW_RESOURCE))).contents
                asset = files("cloudwright_mcp").joinpath("static", "review-change.html").read_text(encoding="utf-8")
                assert page.text == asset

    review = StdioServerParameters(command=str(CLI), args=["mcp", "--transport", "stdio", "--tools", "review"], env=env)
    async with stdio_client(review) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert names == set(expected_groups["review"]), names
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

    limit = asyncio.Semaphore(3)

    async def check_group(name: str, expected: tuple[str, ...]) -> None:
        server = StdioServerParameters(command=str(CLI), args=["mcp", "--transport", "stdio", "--tools", name], env=env)
        async with limit, stdio_client(server) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as session:
                await session.initialize()
                registered = {tool.name for tool in (await session.list_tools()).tools}
                assert registered == set(expected), (name, registered, expected)

    await asyncio.gather(
        *(check_group(name, expected) for name, expected in expected_groups.items() if name != "review")
    )
    print(f"Installed MCP exposes {len(expected_names)} tools in {len(expected_groups)} exact groups")
    return {"tools": sorted(expected_names), "groups": {name: sorted(group) for name, group in expected_groups.items()}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    executed = Path.cwd().resolve()
    assert not executed.is_relative_to(SOURCE), "Run with cwd outside the source checkout"
    for package in PACKAGES:
        assert version(package) == args.version, (package, version(package), args.version)
    line = release_line(args.version)
    os.environ.pop("CLOUDWRIGHT_API_KEY", None)
    os.environ.pop("CLOUDWRIGHT_REQUIRE_AUTH", None)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        os.environ.pop(name, None)
    os.environ.update(
        {
            "NO_COLOR": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "AWS_EC2_METADATA_DISABLED": "true",
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "",
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
            "OPENAI_BASE_URL": "http://127.0.0.1:9",
        }
    )

    reports = check_cli()
    calm = check_calm_cli() if line != "1.11" else None
    check_http(reports)
    inventory = asyncio.run(check_mcp(reports, line))
    destination = os.environ.get("CLOUDWRIGHT_RELEASE_ARTIFACTS")
    if destination:
        output = Path(destination)
        output.mkdir(parents=True, exist_ok=True)
        (output / "paired-review.json").write_text(json.dumps(reports, indent=2) + "\n", encoding="utf-8")
        (output / "release-features.json").write_text(
            json.dumps({"version": args.version, "calm": calm, "mcp": inventory}, indent=2) + "\n", encoding="utf-8"
        )
    print(f"Cloudwright {args.version}: six installed CLI, HTTP and stdio review cases matched")


if __name__ == "__main__":
    main()
