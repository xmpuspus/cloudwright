"""Exercise the release smoke test with stub commands and stub servers on this machine."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import smoke_release_wheels as smoke

VERSION = "1.11.0"
INDEX = b'<script src="/assets/app.js"></script><link href="/assets/app.css">'
ASSETS = {"index.html": INDEX, "assets/app.js": b"script", "assets/app.css": b"style"}

WEB_STUB = """
import http.server, json, os, pathlib, sys
pathlib.Path("pid").write_text(str(os.getpid()))
files = json.loads(pathlib.Path("served.json").read_text())

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.lstrip("/") or "index.html"
        health = path == "api/health"
        body = json.dumps({"status": "degraded", "version": "1.11.0"}) if health else files.get(path, "")
        self.send_response(503 if health else 200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass

http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
"""

MCP_STUB = """
import json, os, pathlib, sys
pathlib.Path("pid").write_text(str(os.getpid()))
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        result = {"serverInfo": {"name": "cloudwright"}}
    elif message.get("method") == "tools/list":
        result = {"tools": [{"name": "one"}, {"name": "two"}]}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


class ReleaseSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory(prefix="cloudwright-smoke-test-")
        self.addCleanup(root.cleanup)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.root = Path(root.name).resolve()
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()
        for name in smoke.PACKAGES:
            (self.wheels / f"{name.replace('-', '_')}-{VERSION}-py3-none-any.whl").touch()
        self.web_wheel = self.root / "web.whl"
        with ZipFile(self.web_wheel, "w") as archive:
            for name, content in ASSETS.items():
                archive.writestr(smoke.STATIC + name, content)
        self.env = dict(os.environ)

    def assert_stopped(self) -> None:
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "pid").read_text()), 0)

    def exit_first(self, message: dict) -> str:
        time.sleep(1)
        return "x" * 100_000

    def stub(self, source: str) -> list:
        return [sys.executable, "-c", textwrap.dedent(source)]

    def check_web(self, served: dict) -> None:
        (self.root / "served.json").write_text(json.dumps({name: body.decode() for name, body in served.items()}))

        def command(port: int) -> list:
            return [*self.stub(WEB_STUB), str(port)]

        smoke.check_web(command, self.web_wheel, VERSION, cwd=self.root, env=self.env, timeout=30)

    def installed(self, core: str = VERSION, shown: str = VERSION):
        def fake(command, **_):
            if command[-1] == "--version":
                return f"cloudwright {shown}\n"
            found = {name: [VERSION, VERSION, str(self.root / "venv/module.py")] for name in smoke.PACKAGES}
            found["cloudwright-ai"][0] = core
            return json.dumps(found)

        return patch.object(smoke, "run", side_effect=fake)

    def check_versions(self) -> None:
        smoke.check_versions(
            Path("python"), Path("cloudwright"), self.root / "venv", VERSION, cwd=self.root, env=self.env
        )

    def test_a_failed_step_is_named_and_exits_nonzero(self) -> None:
        def fake(command, **_):
            if "cost" in command:
                raise ValueError("exit 1 from cloudwright cost")
            return ""

        with (
            patch.object(smoke.sys, "argv", ["smoke", str(self.wheels), VERSION]),
            patch.object(smoke, "run", side_effect=fake) as run,
            patch.object(smoke, "check_versions"),
            self.assertRaises(SystemExit) as stopped,
        ):
            smoke.main()
        self.assertEqual(stopped.exception.code, "Release smoke test failed at cost: exit 1 from cloudwright cost")
        self.assertIn("cost", run.call_args.args[0])

    def test_a_command_that_exits_nonzero_fails_with_its_output(self) -> None:
        with self.assertRaisesRegex(ValueError, "(?s)exit 3 .*broken"):
            smoke.run(self.stub("print('broken'); raise SystemExit(3)"), cwd=self.root, env=self.env)

    def test_a_version_that_does_not_match_fails(self) -> None:
        with self.installed():
            self.check_versions()
        with self.installed(core="1.10.1"), self.assertRaisesRegex(ValueError, "cloudwright-ai is 1.10.1 installed"):
            self.check_versions()
        with self.installed(shown="1.10.1"), self.assertRaisesRegex(ValueError, "--version shows"):
            self.check_versions()

    def test_a_web_server_that_serves_the_wheel_passes_and_stops(self) -> None:
        self.check_web(ASSETS)
        self.assert_stopped()

    def test_a_changed_served_asset_fails_and_stops_the_server(self) -> None:
        with self.assertRaisesRegex(ValueError, "/assets/app.js answered 200 and differs"):
            self.check_web(ASSETS | {"assets/app.js": b"stale"})
        self.assert_stopped()

    def test_a_web_server_that_does_not_start_fails(self) -> None:
        def command(_: int) -> list:
            return self.stub("raise SystemExit('no uvicorn')")

        with self.assertRaisesRegex(ValueError, "(?s)exited with code 1.*no uvicorn"):
            smoke.check_web(command, self.web_wheel, VERSION, cwd=self.root, env=self.env)

    def test_an_mcp_server_needs_the_documented_tool_count(self) -> None:
        smoke.check_mcp(self.stub(MCP_STUB), 2, cwd=self.root, env=self.env)
        self.assert_stopped()
        with self.assertRaisesRegex(ValueError, "lists 2 tools, the docs state 24"):
            smoke.check_mcp(self.stub(MCP_STUB), 24, cwd=self.root, env=self.env)
        self.assert_stopped()

    def test_an_mcp_server_that_does_not_start_or_answer_fails(self) -> None:
        silent = "import os, pathlib, time; pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(60)"
        with self.assertRaisesRegex(ValueError, "no answer to initialize"):
            smoke.check_mcp(self.stub(silent), 2, cwd=self.root, env=self.env, timeout=5)
        self.assert_stopped()
        exits = self.stub("raise SystemExit('no mcp')")
        with self.assertRaisesRegex(ValueError, "(?s)closed its output before it answered initialize.*no mcp"):
            smoke.check_mcp(exits, 2, cwd=self.root, env=self.env)
        # A server that is gone before the first write breaks the pipe.
        with patch.object(smoke.json, "dumps", side_effect=self.exit_first):
            with self.assertRaisesRegex(ValueError, "closed its output"):
                smoke.check_mcp(exits, 2, cwd=self.root, env=self.env)

    def test_the_wheel_folder_and_the_documented_tool_count_are_checked(self) -> None:
        self.assertEqual(smoke.expected_tool_count(), 24)
        (self.wheels / "unreviewed.whl").touch()
        with self.assertRaisesRegex(ValueError, "exactly the four"):
            smoke.wheel_files(self.wheels, VERSION)

    def test_ci_tests_the_wheels_after_the_verifier_and_before_the_upload(self) -> None:
        workflow = (smoke.REPOSITORY / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        steps = (
            "release_wheels.py inspect",
            'smoke_release_wheels.py "$RUNNER_TEMP/ci-distributions/wheels"',
            "actions/upload-artifact@",
        )
        positions = [workflow.index(text) for text in steps]
        self.assertEqual(positions, sorted(positions))

    def test_the_checks_run_without_model_keys_or_import_paths(self) -> None:
        secrets = {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "b", "PYTHONPATH": "packages/core"}
        with patch.dict(os.environ, secrets):
            self.assertFalse(secrets.keys() & smoke.clean_environment().keys())


if __name__ == "__main__":
    unittest.main()
