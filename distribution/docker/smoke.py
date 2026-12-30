"""Check the built images without model keys or a network connection."""

import json
import select
import subprocess
import sys
import time


def smoke_mcp(image):
    command = ["docker", "run", "--rm", "--network", "none", "--interactive", image]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as process:

        def send(message):
            raw = json.dumps({"jsonrpc": "2.0", **message}).encode()
            process.stdin.write(raw + b"\n")

        def receive(request_id):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                ready, _, _ = select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))
                if not ready:
                    break
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError("The MCP image closed standard output early")
                message = json.loads(line)
                if message.get("id") == request_id:
                    return message["result"]
            raise TimeoutError(f"No MCP result for request {request_id}")

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "cloudwright-container-check", "version": "1"},
                    },
                }
            )
            assert "tools" in receive(1)["capabilities"]
            send({"method": "notifications/initialized"})
            send({"id": 2, "method": "tools/list"})
            tools = {tool["name"] for tool in receive(2)["tools"]}
            assert {"review_change", "get_approved_pattern"} <= tools, sorted(tools)
            print(f"MCP image initialized over stdio and listed {len(tools)} tools")
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
    assert process.returncode == 0, process.returncode


def smoke_web(image):
    command = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "python"]
    refused = subprocess.run(
        [*command, image, "-c", "import cloudwright_web.app"], capture_output=True, text=True, timeout=30
    )
    assert refused.returncode != 0 and "Refusing to start an unauthenticated server" in refused.stderr
    check = """
from fastapi.testclient import TestClient
from cloudwright.catalog.store import Catalog
from cloudwright_web.app import app

with Catalog().read_snapshot() as digest:
    assert len(digest) == 64
with TestClient(app) as client:
    assert client.get("/api/health/live").status_code == 200
    page = client.get("/")
    assert page.status_code == 200 and "Cloudwright" in page.text
    assert client.get("/api/spec/example").status_code == 401
    assert client.get("/api/spec/example", headers={"x-api-key": "fixture-key"}).status_code == 200
"""
    subprocess.run([*command, "-e", "CLOUDWRIGHT_API_KEY=fixture-key", image, "-c", check], check=True, timeout=30)
    print("Web image passed the catalog, liveness, packaged canvas, and authentication checks")


if __name__ == "__main__":
    mcp_image, web_image = sys.argv[1:]
    smoke_mcp(mcp_image)
    smoke_web(web_image)
