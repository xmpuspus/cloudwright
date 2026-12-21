#!/usr/bin/env python3
"""Check clean-install CLI, loopback web, and real stdio behavior for four wheels."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from release_acceptance import CALM_VERSION, release_line
from release_wheels import directory_bytes

MODULES = {
    "cloudwright-ai": "cloudwright",
    "cloudwright-ai-cli": "cloudwright_cli",
    "cloudwright-ai-web": "cloudwright_web",
    "cloudwright-ai-mcp": "cloudwright_mcp",
}
ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "packages" / "web" / "frontend"


def offline_env() -> dict[str, str]:
    excluded = {"PYTHONPATH", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLOUDWRIGHT_API_KEY", "CLOUDWRIGHT_REQUIRE_AUTH"}
    env = {key: value for key, value in os.environ.items() if key not in excluded}
    return env | {
        "PYTHON_DOTENV_DISABLED": "1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "ANTHROPIC_API_KEY": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "NO_COLOR": "1",
    }


def check_installed(version_number: str) -> Path:
    for distribution, module in MODULES.items():
        imported = import_module(module)
        path = Path(imported.__file__).resolve()
        if version(distribution) != version_number or not path.is_relative_to(Path(sys.prefix).resolve()):
            raise RuntimeError(f"{distribution} does not resolve to installed {version_number}: {path}")
        print(f"{distribution} {version_number} imported from {path}")
    return Path(import_module("cloudwright_web").__file__).parent / "static"


def check_cli(cli: Path, work: Path, env: dict[str, str], version_number: str) -> dict:
    import yaml

    def run(*args: str) -> str:
        result = subprocess.run(
            [str(cli), *args],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if result.returncode:
            raise RuntimeError(f"cloudwright {' '.join(args)} failed: {result.stdout}{result.stderr}")
        return result.stdout

    if run("--version").strip().split()[-1] != version_number:
        raise RuntimeError("Installed CLI reports the wrong version")
    run("init", "--template", "three_tier_web")
    spec = yaml.safe_load((work / "spec.yaml").read_text(encoding="utf-8"))
    if not {"web", "db"}.issubset(component["id"] for component in spec["components"]):
        raise RuntimeError("Packaged three-tier template lacks web or database components")
    estimate = json.loads(run("--json", "cost", "spec.yaml"))["data"]["estimate"]
    if not estimate["breakdown"] or estimate["monthly_total"] <= 0:
        raise RuntimeError("Packaged catalog did not produce a positive template estimate")
    migration = json.loads(run("--json", "migrate", "demo"))["data"]
    if len(migration["assessment"]["transition"]["waves"]) != 5 or migration["evidence_pack"]["passed"] != 22:
        raise RuntimeError("Packaged migration demo did not produce five waves and 22 satisfied criteria")
    integration = run("integrate", "--harness", "claude-code")
    match = re.search(r"\{.*\}", integration, re.DOTALL)
    if match is None or json.loads(match[0])["mcpServers"]["cloudwright"] != {
        "command": "cloudwright",
        "args": ["mcp"],
    }:
        raise RuntimeError("The clean README onboarding run did not generate the documented MCP wiring")
    print(
        f"CLI created the three-tier spec, estimated ${estimate['monthly_total']:.2f}/month and passed the migration demo"
    )
    return spec


def check_terminal(cli: Path, work: Path, env: dict[str, str]) -> None:
    validator = Path(env["CLOUDWRIGHT_CALM_BIN"])
    case_env = env | {"CLOUDWRIGHT_TUI_BIN": str(cli)}
    result = subprocess.run(
        [str(validator), "--version"], cwd=work, env=case_env, check=True, capture_output=True, text=True, timeout=20
    )
    if result.stdout.strip() != CALM_VERSION:
        raise RuntimeError(f"The installed terminal journey needs CALM {CALM_VERSION}")
    evidence = Path(env.get("CLOUDWRIGHT_RELEASE_ARTIFACTS", work)) / "terminal"
    evidence.mkdir(parents=True, exist_ok=True)
    case_env["CLOUDWRIGHT_TUI_EVIDENCE"] = str(evidence)
    junit = evidence / "pytest.xml"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--import-mode=importlib",
            "-o",
            "pythonpath=",
            "-q",
            "-x",
            f"--junitxml={junit}",
            str(ROOT / "packages/cli/tests/test_tui_pty.py"),
        ],
        cwd=work,
        env=case_env,
        check=True,
        timeout=240,
    )
    cases = ElementTree.parse(junit).findall(".//testcase")
    names = {case.get("name") for case in cases}
    required_cases = {
        "test_calm_relationship_round_trip_from_keyboard",
        "test_required_calm_without_validator_preserves_offline_review_and_exits_unsatisfied",
        "test_tui_at_real_terminal_width[80]",
        "test_tui_at_real_terminal_width[120]",
    }
    if not required_cases <= names or any(case.find("skipped") is not None for case in cases):
        raise RuntimeError("Mandatory installed terminal cases were missing or skipped")
    print(f"Installed terminal passed {len(cases)} real PTY cases")


async def check_stdio(cli: Path, spec: dict, work: Path, env: dict[str, str]) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    for groups in ([], ["--tools", "review"]):
        server = StdioServerParameters(
            command=str(cli), args=["mcp", "--transport", "stdio", *groups], env=env, cwd=work
        )
        async with asyncio.timeout(30), stdio_client(server) as (read, write), ClientSession(read, write) as session:
            initialized = await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            if "review_architecture" not in names or ("design_architecture" in names) != (not groups):
                raise RuntimeError(f"MCP did not expose the expected stdio tools: {sorted(names)}")
            result = await session.call_tool("review_architecture", {"spec_json": spec, "compliance": ["soc2"]})
            if result.isError or not result.content or not isinstance(result.content[0], TextContent):
                raise RuntimeError(f"Installed review_architecture failed: {result.content}")
            report = json.loads(result.content[0].text)
            if report.get("blocking_count", 0) < 1 or not report.get("findings"):
                raise RuntimeError("Installed review_architecture did not report the known control findings")
            print(f"MCP {initialized.serverInfo.name} stdio listed {len(names)} tools and reviewed the packaged spec")


def check_plan(base_url: str, spec: dict) -> None:
    for run_plan, expected_status, expected_reason in (
        (False, "skipped", "validate_only"),
        (True, "blocked", "credentials"),
    ):
        request = Request(
            f"{base_url}/api/plan",
            data=json.dumps({"spec": spec, "target": "terraform", "run_plan": run_plan}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=15) as response:
            result = json.load(response)
        if (
            result["ok"] is not (not run_plan)
            or not result["validated"]
            or result["plan_ran"]
            or result["validation"]["status"] != "passed"
            or result["preview"]["status"] != expected_status
            or result["preview"]["reason"] != expected_reason
        ):
            raise RuntimeError(f"Installed API conflates Terraform validation and preview: {result}")
    print("Installed HTTP plan separated successful validation, skipped preview, and blocked preview")


def check_web(
    static: Path, work: Path, env: dict[str, str], frontend_build: Path | None, browser: bool, spec: dict
) -> None:
    assets = directory_bytes(static)
    if frontend_build and assets != directory_bytes(frontend_build):
        raise RuntimeError("Installed web assets differ from the current locked frontend build")
    index = assets["index.html"]
    references = re.findall(rb'(?:src|href)="(/assets/[^"]+)"', index)
    if not {".js", ".css"} <= {Path(os.fsdecode(reference)).suffix for reference in references}:
        raise RuntimeError("Installed index does not reference built JavaScript and CSS")

    terraform = work / "terraform-fixture"
    terraform.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  init|validate) exit 0 ;;\n"
        "  plan) echo 'No valid credential sources found' >&2; exit 1 ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    terraform.chmod(0o700)
    web_env = env | {
        "CLOUDWRIGHT_TF_BINARY": str(terraform),
        "CLOUDWRIGHT_TF_LOCK_FILE": "",
        "CLOUDWRIGHT_TF_MIRROR": "",
    }
    if browser:
        web_env["CLOUDWRIGHT_TRUST_PROXY"] = "1"
    with socket.socket() as listener, (work / "uvicorn.log").open("w+", encoding="utf-8") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        fd = listener.fileno()
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "cloudwright_web.app:app", "--fd", str(fd)],
            cwd=work,
            env=web_env,
            pass_fds=(fd,),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(30):
                try:
                    with urlopen(base_url, timeout=1) as response:
                        if response.read() != index:
                            raise RuntimeError("Loopback response differs from the installed index")
                    break
                except (URLError, TimeoutError):
                    if server.poll() is not None:
                        break
                    time.sleep(0.1)
            else:
                raise RuntimeError("Installed web server did not start")
            if server.poll() is not None:
                log.seek(0)
                raise RuntimeError(f"Installed web server stopped: {log.read()}")
            for reference in references:
                link = os.fsdecode(reference)
                with urlopen(f"{base_url}{link}", timeout=5) as response:
                    if response.read() != assets[link.lstrip("/")]:
                        raise RuntimeError(f"Served asset differs from installed bytes: {link}")
            print(f"Loopback served the installed index and {len(references)} exact assets")
            check_plan(base_url, spec)
            if browser:
                evidence = Path(env["CLOUDWRIGHT_RELEASE_ARTIFACTS"]).resolve() / "browser"
                evidence.mkdir(parents=True, exist_ok=True)
                browser_env = env | {
                    "HOME": os.environ.get("HOME", str(work)),
                    "CLOUDWRIGHT_TEST_URL": base_url,
                    "CLOUDWRIGHT_BROWSER_OUTPUT": str(evidence),
                }
                subprocess.run(["npm", "run", "test:e2e"], cwd=FRONTEND, env=browser_env, check=True, timeout=600)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--frontend-build", type=Path)
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    if sys.prefix == sys.base_prefix:
        parser.error("Run with the Python interpreter from the clean wheel installation")
    if args.browser and not os.environ.get("CLOUDWRIGHT_RELEASE_ARTIFACTS"):
        parser.error("Set CLOUDWRIGHT_RELEASE_ARTIFACTS to the browser evidence directory")
    env = offline_env()
    line = release_line(args.version)
    if args.browser and line != "1.11" and env.get("CLOUDWRIGHT_BROWSER_CALM_POLICY") != "1":
        parser.error("Enable the required CALM browser journey with the release acceptance environment")
    if (
        args.browser
        and line in {"1.13", "1.14", "2.0"}
        and not Path(env.get("CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP", "")).is_file()
    ):
        parser.error("Set CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP to the tagged source fixture")
    cli = Path(sys.executable).with_name("cloudwright")
    static = check_installed(args.version)
    with TemporaryDirectory(prefix="cloudwright-wheel-smoke-") as directory:
        work = Path(directory).resolve()
        env["HOME"] = str(work)
        spec = check_cli(cli, work, env, args.version)
        if line != "1.11":
            check_terminal(cli, work, env)
        check_web(static, work, env, args.frontend_build, args.browser, spec)
        asyncio.run(check_stdio(cli, spec, work, env))


if __name__ == "__main__":
    main()
