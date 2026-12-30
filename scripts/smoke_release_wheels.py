#!/usr/bin/env python3
"""Install the built wheels into a clean environment and check that they work, before publication."""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile

from release_wheels import PACKAGES, STATIC

REPOSITORY = Path(__file__).resolve().parents[1]
# The release metadata test holds the tool count that the docs state.
DOCUMENTED_TOOLS = REPOSITORY / "packages/core/tests/test_release_metadata.py"
CORE, CLI, WEB, MCP = PACKAGES
# The check installs these by path, so pip does not notice a wheel that forgets to declare one of them.
NEEDS = {CLI: {CORE}, WEB: {CORE}, MCP: {CORE, CLI}}
PROTOCOL = "2025-06-18"
REVIEW_APP_URI = "ui://cloudwright/review-change.html"
REVIEW_APP_MIME_TYPE = "text/html;profile=mcp-app"
_REVIEW_APP_HTML = """
import json
from importlib.resources import files
print(json.dumps(files("cloudwright_mcp").joinpath("static", "review-change.html").read_text(encoding="utf-8")))
"""
_VERSIONS = """
import importlib, json, sys
from importlib.metadata import version
found = {}
for name in sys.argv[1:]:
    module = importlib.import_module(name.replace("-ai", "").replace("-", "_"))
    found[name] = [version(name), module.__version__, module.__file__]
print(json.dumps(found))
"""


class SmokeFailure(Exception):
    pass


@contextmanager
def step(name: str) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    except Exception as error:
        raise SmokeFailure(f"{name}: {error}") from error
    print(f"ok {name} ({time.monotonic() - start:.1f}s)", flush=True)


def run(command: list, *, cwd: Path, env: dict, timeout: int = 120) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        output = (result.stdout + result.stderr)[-3000:]
        raise ValueError(f"exit {result.returncode} from {' '.join(map(str, command))}\n{output}")
    return result.stdout


def clean_environment() -> dict:
    """The caller's environment without import paths, model keys or Cloudwright settings."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        and not key.endswith(("_API_KEY", "_AUTH_TOKEN"))
        and not key.startswith("CLOUDWRIGHT_")
    }
    return env | {"PYTHON_DOTENV_DISABLED": "1", "PYTHONNOUSERSITE": "1"}


def wheel_files(folder: Path, version: str) -> list[Path]:
    paths = [folder.resolve() / f"{name.replace('-', '_')}-{version}-py3-none-any.whl" for name in PACKAGES]
    if set(paths) != set(folder.resolve().iterdir()):
        raise ValueError(f"{folder} must contain exactly the four Cloudwright wheels for {version}")
    for name, path in zip(PACKAGES, paths, strict=True):
        with ZipFile(path) as wheel:
            metadata = wheel.read(f"{path.name.removesuffix('-py3-none-any.whl')}.dist-info/METADATA").decode()
        declared = set(re.findall(r"^Requires-Dist: ([\w.-]+)", metadata, re.MULTILINE))
        if missing := NEEDS.get(name, set()) - declared:
            raise ValueError(f"{name} does not declare that it needs {', '.join(sorted(missing))}")
    return paths


def expected_tool_count(source: Path = DOCUMENTED_TOOLS) -> int:
    found = re.search(r'"(\d+) tools in \d+ groups" in readme', source.read_text(encoding="utf-8"))
    if not found:
        raise ValueError(f"{source} no longer states the documented MCP tool count")
    return int(found[1])


def check_versions(environment: Path, names: list[str], version: str, *, cwd: Path, env: dict) -> None:
    found = json.loads(run([environment / "bin/python", "-c", _VERSIONS, *names], cwd=cwd, env=env))
    for name in names:
        installed, imported, source = found[name]
        if (installed, imported) != (version, version):
            raise ValueError(f"{name} is {installed} installed and {imported} imported, expected {version}")
        if not Path(source).resolve().is_relative_to(environment.resolve()):
            raise ValueError(f"{name} was imported from {source}, outside the new environment")
    shown = run([environment / "bin/cloudwright", "--version"], cwd=cwd, env=env).strip()
    if shown != f"cloudwright {version}":
        raise ValueError(f"cloudwright --version shows {shown!r}, expected 'cloudwright {version}'")


def check_design(cli: Path, *, cwd: Path, env: dict) -> None:
    def data(*arguments: str) -> dict:
        return json.loads(run([cli, "--json", *arguments], cwd=cwd, env=env))["data"]

    with step("init"):
        run([cli, "init", "--template", "three_tier_web", "--output", "design.yaml"], cwd=cwd, env=env)
    with step("cost"):
        total = data("cost", "design.yaml")["estimate"]["monthly_total"]
        if not total > 0:
            raise ValueError(f"monthly total is {total}")
    with step("validate"):
        # JSON output exits 0 when the checks ran, also when the template fails one of them.
        results = data("validate", "design.yaml", "--well-architected")["results"]
        if not results or not all(result["checks"] for result in results):
            raise ValueError("validation ran no checks")
    with step("export terraform"):
        run([cli, "export", "design.yaml", "--format", "terraform", "--output", "infra"], cwd=cwd, env=env)
        if not re.search(r'^resource "aws_', (cwd / "infra/main.tf").read_text(encoding="utf-8"), re.MULTILINE):
            raise ValueError("infra/main.tf has no AWS resource")


@contextmanager
def server(command: list, *, cwd: Path, env: dict, log: Path, **pipes) -> Iterator[subprocess.Popen]:
    """Run a server for the duration of the block, and stop it also after a failure."""
    with log.open("w", encoding="utf-8") as errors:
        pipes.setdefault("stdout", errors)
        # Popen as a context closes the pipes after the server stops.
        with subprocess.Popen(command, cwd=cwd, env=env, stderr=errors, text=True, **pipes) as process:
            try:
                yield process
            except Exception as error:
                raise ValueError(f"{error}\n{log.read_text(errors='replace')[-3000:]}") from error
            finally:
                if process.stdin:
                    # A server that already exited breaks the pipe. The failure above says why it exited.
                    with suppress(OSError):
                        process.stdin.close()
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()


def fetch(url: str) -> tuple[int, bytes]:
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=10) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def check_web(
    command: Callable[[int], list], wheel: Path, version: str, *, cwd: Path, env: dict, timeout: float = 60
) -> None:
    with ZipFile(wheel) as archive:
        assets = {
            name.removeprefix(STATIC): archive.read(name)
            for name in archive.namelist()
            if name.startswith(STATIC) and not name.endswith("/")
        }
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with server(command(port), cwd=cwd, env=env, log=cwd / "web.log") as process:
        deadline = time.monotonic() + timeout
        while True:
            if process.poll() is not None:
                raise ValueError(f"the web server exited with code {process.returncode}")
            try:
                status, body = fetch(f"{base}/api/health")
                break
            except (URLError, ConnectionError, TimeoutError, HTTPException) as error:
                if time.monotonic() > deadline:
                    raise ValueError(f"the web server did not answer in {timeout} seconds") from error
                time.sleep(0.2)
        # The check runs without a model key, so the route must say that it is degraded.
        health = json.loads(body)
        if status != 503 or health.get("status") != "degraded":
            raise ValueError(f"/api/health answered {status} {body[:200]!r}")
        if health.get("version") != version:
            raise ValueError(f"/api/health reports version {health.get('version')}, expected {version}")

        status, page = fetch(f"{base}/")
        linked = re.findall(r'(?:src|href)="/(assets/[^"]+)"', page.decode("utf-8", "replace"))
        if status != 200 or page != assets["index.html"]:
            raise ValueError(f"/ answered {status} and is not the index.html of the wheel")
        for suffix in (".js", ".css"):
            if not any(name.endswith(suffix) for name in linked):
                raise ValueError(f"/ links no {suffix} file")
        for name in sorted({*linked, *assets} - {"index.html"}):
            status, content = fetch(f"{base}/{name}")
            if status != 200 or content != assets.get(name):
                raise ValueError(f"/{name} answered {status} and differs from the file in the wheel")


def installed_review_app(environment: Path, version: str, *, cwd: Path, env: dict) -> str | None:
    if tuple(map(int, version.split(".")[:2])) < (1, 13):
        return None
    html = json.loads(run([environment / "bin/python", "-c", _REVIEW_APP_HTML], cwd=cwd, env=env))
    if not isinstance(html, str) or not html.strip():
        raise ValueError("the installed MCP review app is empty")
    return html


def check_mcp(
    command: list, tools: int, *, cwd: Path, env: dict, timeout: float = 60, review_html: str | None = None
) -> None:
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
    with server(command, cwd=cwd, env=env, log=cwd / "mcp.log", **pipes) as process:
        lines: queue.Queue[str] = queue.Queue()

        def read() -> None:
            for line in process.stdout:
                lines.put(line)
            lines.put("")

        threading.Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + timeout

        def send(message: dict) -> None:
            # After the server exits, the read of its answer reports it.
            with suppress(BrokenPipeError):
                process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                process.stdin.flush()

        def request(number: int, method: str, params: dict) -> dict:
            send({"id": number, "method": method, "params": params})
            late = ValueError(f"no answer to {method} in {timeout} seconds")
            while True:
                # Also a server that never stops sending messages must meet the deadline.
                if time.monotonic() > deadline:
                    raise late
                try:
                    line = lines.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    raise late from None
                if not line:
                    raise ValueError(f"the MCP server closed its output before it answered {method}")
                message = json.loads(line)
                if message.get("id") == number:
                    if "result" not in message:
                        raise ValueError(f"{method} failed: {message.get('error')}")
                    return message["result"]

        client = {"name": "release-smoke", "version": "1"}
        started = request(1, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": client})
        if started["serverInfo"]["name"] != "cloudwright":
            raise ValueError(f"the MCP server calls itself {started['serverInfo']['name']}")
        if started["protocolVersion"] != PROTOCOL:
            raise ValueError(f"the MCP server answers protocol {started['protocolVersion']}, not {PROTOCOL}")
        send({"method": "notifications/initialized"})
        listed = request(2, "tools/list", {})["tools"]
        names = {tool["name"] for tool in listed}
        if len(names) != tools:
            raise ValueError(f"the MCP server lists {len(names)} tools, the docs state {tools}")

        if review_html is not None:
            review = next((tool for tool in listed if tool["name"] == "review_change"), {})
            if ((review.get("_meta") or {}).get("ui") or {}).get("resourceUri") != REVIEW_APP_URI:
                raise ValueError("the MCP review tool does not link to its app")
            resources = request(3, "resources/list", {})["resources"]
            apps = [resource for resource in resources if resource.get("uri") == REVIEW_APP_URI]
            if len(apps) != 1 or apps[0].get("mimeType") != REVIEW_APP_MIME_TYPE:
                raise ValueError("the MCP server does not list the review app with the expected MIME type")
            contents = request(4, "resources/read", {"uri": REVIEW_APP_URI})["contents"]
            if (
                len(contents) != 1
                or contents[0].get("uri") != REVIEW_APP_URI
                or contents[0].get("mimeType") != REVIEW_APP_MIME_TYPE
                or contents[0].get("text") != review_html
            ):
                raise ValueError("the MCP server response differs from the installed review app")

            # The client offered no UI capability. The review still needs a text result.
            design = {"name": "Release smoke", "provider": "aws", "region": "us-east-1", "components": []}
            result = request(5, "tools/call", {"name": "review_change", "arguments": {"head": design}})
            if result.get("isError") or not any(
                item.get("type") == "text" and "Policy:" in item.get("text", "") for item in result.get("content", [])
            ):
                raise ValueError("the MCP review tool does not return a text summary")


def install(environment: Path, wheels: list[Path], label: str, *, cwd: Path, env: dict) -> None:
    python = environment / "bin/python"
    with step(f"install {label}"):
        if not python.exists():
            run([sys.executable, "-m", "venv", environment], cwd=cwd, env=env)
        run([python, "-m", "pip", "install", "--quiet", *wheels], cwd=cwd, env=env, timeout=600)
    with step(f"pip check after {label}"):
        run([python, "-m", "pip", "check"], cwd=cwd, env=env)


def smoke(folder: Path, version: str) -> None:
    with step("wheels"):
        wheels = dict(zip(PACKAGES, wheel_files(folder, version), strict=True))
        tools = expected_tool_count()
    with tempfile.TemporaryDirectory(prefix="cloudwright-smoke-") as temporary:
        root = Path(temporary).resolve()
        work, home = root / "work", root / "home"
        with step("temporary folder"):
            if root.is_relative_to(REPOSITORY):
                raise ValueError(f"the temporary folder {root} is inside the checkout")
            work.mkdir()
            home.mkdir()
        # pip keeps the caller's settings and cache. The product must not read the caller's home.
        pip_env = clean_environment()
        env = pip_env | {"HOME": str(home)}

        # Two environments, as a user installs them. In one shared environment, the dependencies of
        # one package hide a dependency that another package does not declare.
        cli_env, mcp_env = root / "cli-env", root / "mcp-env"
        cli = cli_env / "bin/cloudwright"
        install(cli_env, [wheels[CORE], wheels[CLI]], "core and CLI", cwd=work, env=pip_env)
        with step("versions of core and CLI"):
            check_versions(cli_env, [CORE, CLI], version, cwd=work, env=env)
        check_design(cli, cwd=work, env=env)
        with step("migrate demo"):
            run([cli, "migrate", "demo"], cwd=work, env=env)
        install(cli_env, [wheels[WEB]], "web beside the CLI", cwd=work, env=pip_env)
        with step("web app"):
            # BROWSER=true keeps the command from opening a browser.
            browser = env | {"BROWSER": "true"}
            check_web(
                lambda port: [cli, "chat", "--web", "--port", str(port)], wheels[WEB], version, cwd=work, env=browser
            )

        install(mcp_env, [wheels[CORE], wheels[CLI], wheels[MCP]], "core, CLI and MCP", cwd=work, env=pip_env)
        with step("installed MCP review app"):
            review_html = installed_review_app(mcp_env, version, cwd=work, env=env)
        # The MCP Registry starts the package by its name. The docs also tell users to run `cloudwright mcp`.
        for label, command in (("cloudwright-ai-mcp", [MCP]), ("cloudwright mcp", ["cloudwright", "mcp"])):
            with step(label):
                check_mcp(
                    [mcp_env / "bin" / command[0], *command[1:]], tools, cwd=work, env=env, review_html=review_html
                )
        install(mcp_env, [wheels[WEB]], "web beside MCP", cwd=work, env=pip_env)
        with step("versions of all four"):
            check_versions(mcp_env, list(PACKAGES), version, cwd=work, env=env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheels", type=Path, help="folder with the four checked wheels")
    parser.add_argument("version")
    arguments = parser.parse_args()
    start = time.monotonic()
    try:
        smoke(arguments.wheels, arguments.version)
    except SmokeFailure as failure:
        sys.exit(f"Release smoke test failed at {failure}")
    print(f"Release smoke test passed for {arguments.version} in {time.monotonic() - start:.0f}s")


if __name__ == "__main__":
    main()
