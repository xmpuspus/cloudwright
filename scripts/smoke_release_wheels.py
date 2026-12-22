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
WEB_SERVER = ("-m", "uvicorn", "cloudwright_web.app:app", "--host", "127.0.0.1", "--port")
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
    return paths


def expected_tool_count(source: Path = DOCUMENTED_TOOLS) -> int:
    found = re.search(r'"(\d+) tools in \d+ groups" in readme', source.read_text(encoding="utf-8"))
    if not found:
        raise ValueError(f"{source} no longer states the documented MCP tool count")
    return int(found[1])


def check_versions(python: Path, cli: Path, environment: Path, version: str, *, cwd: Path, env: dict) -> None:
    found = json.loads(run([python, "-c", _VERSIONS, *PACKAGES], cwd=cwd, env=env))
    for name in PACKAGES:
        installed, imported, source = found[name]
        if (installed, imported) != (version, version):
            raise ValueError(f"{name} is {installed} installed and {imported} imported, expected {version}")
        if not Path(source).resolve().is_relative_to(environment.resolve()):
            raise ValueError(f"{name} was imported from {source}, outside the new environment")
    shown = run([cli, "--version"], cwd=cwd, env=env).strip()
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
        if 'resource "aws_' not in (cwd / "infra/main.tf").read_text(encoding="utf-8"):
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
        # Without a model key the route answers 503 and "degraded".
        health = json.loads(body)
        if status not in (200, 503) or health.get("status") not in ("ok", "degraded"):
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


def check_mcp(command: list, tools: int, *, cwd: Path, env: dict, timeout: float = 60) -> None:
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
            while True:
                try:
                    line = lines.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    raise ValueError(f"no answer to {method} in {timeout} seconds") from None
                if not line:
                    raise ValueError(f"the MCP server closed its output before it answered {method}")
                message = json.loads(line)
                if message.get("id") == number:
                    if "result" not in message:
                        raise ValueError(f"{method} failed: {message.get('error')}")
                    return message["result"]

        client = {"name": "release-smoke", "version": "1"}
        started = request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client})
        if started["serverInfo"]["name"] != "cloudwright":
            raise ValueError(f"the MCP server calls itself {started['serverInfo']['name']}")
        send({"method": "notifications/initialized"})
        listed = request(2, "tools/list", {})["tools"]
        if len(listed) != tools:
            raise ValueError(f"the MCP server lists {len(listed)} tools, the docs state {tools}")


def smoke(folder: Path, version: str) -> None:
    with step("wheels"):
        wheels = wheel_files(folder, version)
        tools = expected_tool_count()
    with tempfile.TemporaryDirectory(prefix="cloudwright-smoke-") as temporary:
        root = Path(temporary).resolve()
        environment, work, home = root / "venv", root / "work", root / "home"
        work.mkdir()
        home.mkdir()
        python, cli = environment / "bin/python", environment / "bin/cloudwright"
        env = clean_environment()
        with step("create environment"):
            if root.is_relative_to(REPOSITORY):
                raise ValueError(f"the temporary folder {root} is inside the checkout")
            run([sys.executable, "-m", "venv", environment], cwd=work, env=env)
        with step("install"):
            run([python, "-m", "pip", "install", "--quiet", *wheels], cwd=work, env=env, timeout=600)
        with step("pip check"):
            run([python, "-m", "pip", "check"], cwd=work, env=env)
        # pip keeps the caller's settings and cache. The product must not read the caller's home.
        env["HOME"] = str(home)
        with step("versions"):
            check_versions(python, cli, environment, version, cwd=work, env=env)
        check_design(cli, cwd=work, env=env)
        with step("migrate demo"):
            run([cli, "migrate", "demo"], cwd=work, env=env)
        with step("web app"):
            web = next(path for path in wheels if path.name.startswith("cloudwright_ai_web-"))
            check_web(lambda port: [python, *WEB_SERVER, str(port)], web, version, cwd=work, env=env)
        with step("mcp server"):
            check_mcp([cli, "mcp"], tools, cwd=work, env=env)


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
