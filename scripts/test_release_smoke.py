"""Exercise the release smoke test with stub commands and stub servers on this machine."""

from __future__ import annotations

import io
import json
import os
import queue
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
HEALTH = [503, {"status": "degraded", "version": VERSION}]
APP_HTML = "<!doctype html>\n<title>Architecture review</title>\n<p>Review ∆</p>\n"

WEB_STUB = """
import http.server, json, os, pathlib, sys
pathlib.Path("pid").write_text(str(os.getpid()))
files = json.loads(pathlib.Path("served.json").read_text())
health = json.loads(pathlib.Path("health.json").read_text())

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.lstrip("/") or "index.html"
        status, body = (health[0], json.dumps(health[1])) if path == "api/health" else (200, files.get(path, ""))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass

http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
"""

MCP_STUB = """
import json, os, pathlib, sys
pathlib.Path("pid").write_text(str(os.getpid()))
protocol, names = sys.argv[1], sys.argv[2:]
record = pathlib.Path("mcp-app.json")
app = json.loads(record.read_text()) if record.is_file() else {}
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    with pathlib.Path("mcp-requests.jsonl").open("a") as log:
        log.write(line)
    if method == "initialize":
        asked = message["params"]["protocolVersion"]
        result = {"serverInfo": {"name": "cloudwright"}, "protocolVersion": asked if protocol == "same" else protocol}
    elif method == "tools/list":
        result = app.get(method, {"tools": [{"name": name} for name in names]})
    elif method in app:
        result = app[method]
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
            self.write_wheel(name, smoke.NEEDS.get(name, ()))
        self.env = dict(os.environ)

    def write_wheel(self, name: str, needs) -> None:
        identifier = f"{name.replace('-', '_')}-{VERSION}"
        with ZipFile(self.wheels / f"{identifier}-py3-none-any.whl", "w") as wheel:
            lines = [f"Name: {name}", *(f"Requires-Dist: {need}<2,>={VERSION}" for need in needs)]
            wheel.writestr(f"{identifier}.dist-info/METADATA", "\n".join(lines))

    def assert_stopped(self) -> None:
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "pid").read_text()), 0)

    def exit_first(self, message: dict) -> str:
        time.sleep(1)
        return "x" * 100_000

    def stub(self, source: str, *arguments: str) -> list:
        return [sys.executable, "-c", textwrap.dedent(source), *arguments]

    def check_web(self, served: dict = ASSETS, wheel: dict = ASSETS, health: list = HEALTH) -> None:
        web_wheel = self.root / "web.whl"
        with ZipFile(web_wheel, "w") as archive:
            for name, content in wheel.items():
                archive.writestr(smoke.STATIC + name, content)
        (self.root / "served.json").write_text(json.dumps({name: body.decode() for name, body in served.items()}))
        (self.root / "health.json").write_text(json.dumps(health))

        def command(port: int) -> list:
            return self.stub(WEB_STUB, str(port))

        smoke.check_web(command, web_wheel, VERSION, cwd=self.root, env=self.env, timeout=30)

    def check_mcp(self, tools: int, *names: str, protocol: str = "same", review_html: str | None = None) -> None:
        smoke.check_mcp(
            self.stub(MCP_STUB, protocol, *names), tools, cwd=self.root, env=self.env, review_html=review_html
        )

    def installed(self, wrong: str = "", field: int = 0, shown: str = VERSION):
        def fake(command, **_):
            if command[-1] == "--version":
                return f"cloudwright {shown}\n"
            found = {name: [VERSION, VERSION, str(self.root / "venv/module.py")] for name in smoke.PACKAGES}
            if wrong:
                found[wrong][field] = "1.10.1"
            return json.dumps(found)

        return patch.object(smoke, "run", side_effect=fake)

    def check_versions(self) -> None:
        smoke.check_versions(self.root / "venv", list(smoke.PACKAGES), VERSION, cwd=self.root, env=self.env)

    def design_outputs(self, total: float = 12.5, results: list | None = None, terraform: str = ""):
        results = [{"checks": [{"name": "one"}]}] if results is None else results

        def fake(command, *, cwd, **_):
            if "cost" in command:
                return json.dumps({"data": {"estimate": {"monthly_total": total}}})
            if "validate" in command:
                return json.dumps({"data": {"results": results}})
            if "export" in command:
                (cwd / "infra").mkdir(exist_ok=True)
                (cwd / "infra/main.tf").write_text(terraform or 'resource "aws_vpc" "main" {}\n')
            return ""

        return fake

    def test_every_check_runs_in_the_environment_that_it_needs(self) -> None:
        events = []
        design = self.design_outputs()

        def short(path) -> str:
            name = Path(path).name
            if name.endswith(".whl"):
                return name.split("-")[0].removeprefix("cloudwright_ai").lstrip("_") or "core"
            return f"{Path(path).parents[1].name}/{name}" if Path(path).parent.name == "bin" else str(path)

        def fake(command, **options):
            command = [str(part) for part in command]
            if command[1:3] == ["-m", "venv"]:
                environment = Path(command[3])
                (environment / "bin").mkdir(parents=True)
                (environment / "bin/python").touch()
                events.append(f"venv {environment.name}")
            elif "install" in command:
                events.append(f"{short(command[0])} install {' '.join(map(short, command[5:]))}")
            else:
                events.append(" ".join([short(command[0]), *command[1:]]))
            return design(command, **options)

        def versions(environment, names, version, **_):
            events.append(f"versions {environment.name} {' '.join(names)} {version}")

        def web(command, wheel, version, *, env, **_):
            self.assertNotEqual(env.get("HOME"), os.environ.get("HOME"))
            run_as = " ".join([short(command(1)[0]), *command(1)[1:]])
            events.append(f"web {run_as} BROWSER={env['BROWSER']} {short(wheel)} {version}")

        def mcp(command, tools, **_):
            events.append(f"mcp {' '.join([short(command[0]), *command[1:]])} {tools}")

        with (
            patch.object(smoke, "run", side_effect=fake),
            patch.object(smoke, "check_versions", side_effect=versions),
            patch.object(smoke, "check_web", side_effect=web),
            patch.object(smoke, "check_mcp", side_effect=mcp),
            patch.object(smoke, "expected_tool_count", return_value=7),
        ):
            smoke.smoke(self.wheels, VERSION)
        self.assertEqual(
            events,
            [
                "venv cli-env",
                "cli-env/python install core cli",
                "cli-env/python -m pip check",
                "versions cli-env cloudwright-ai cloudwright-ai-cli 1.11.0",
                "cli-env/cloudwright init --template three_tier_web --output design.yaml",
                "cli-env/cloudwright --json cost design.yaml",
                "cli-env/cloudwright --json validate design.yaml --well-architected",
                "cli-env/cloudwright export design.yaml --format terraform --output infra",
                "cli-env/cloudwright migrate demo",
                "cli-env/python install web",
                "cli-env/python -m pip check",
                "web cli-env/cloudwright chat --web --port 1 BROWSER=true web 1.11.0",
                "venv mcp-env",
                "mcp-env/python install core cli mcp",
                "mcp-env/python -m pip check",
                "mcp mcp-env/cloudwright-ai-mcp 7",
                "mcp mcp-env/cloudwright mcp 7",
                "mcp-env/python install web",
                "mcp-env/python -m pip check",
                "versions mcp-env cloudwright-ai cloudwright-ai-cli cloudwright-ai-web cloudwright-ai-mcp 1.11.0",
            ],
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

    def test_an_empty_or_wrong_design_output_fails_its_step(self) -> None:
        with patch.object(smoke, "run", side_effect=self.design_outputs()):
            smoke.check_design(Path("cloudwright"), cwd=self.root, env=self.env)
        for message, outputs in (
            ("cost: monthly total is 0", {"total": 0}),
            ("validate: validation ran no checks", {"results": []}),
            ("validate: validation ran no checks", {"results": [{"checks": []}]}),
            ("export terraform: .* no AWS resource", {"terraform": '# resource "aws_vpc" is left out\n'}),
        ):
            with (
                self.subTest(outputs=outputs),
                patch.object(smoke, "run", side_effect=self.design_outputs(**outputs)),
                self.assertRaisesRegex(smoke.SmokeFailure, message),
            ):
                smoke.check_design(Path("cloudwright"), cwd=self.root, env=self.env)

    def test_a_version_that_does_not_match_fails(self) -> None:
        with self.installed():
            self.check_versions()
        for name in smoke.PACKAGES:
            for field in (0, 1):
                with (
                    self.subTest(name=name, field=field),
                    self.installed(wrong=name, field=field),
                    self.assertRaisesRegex(ValueError, f"{name} is .*1.10.1"),
                ):
                    self.check_versions()
        with self.installed(shown="1.10.1"), self.assertRaisesRegex(ValueError, "--version shows"):
            self.check_versions()

    def test_a_web_server_that_serves_the_wheel_passes_and_stops(self) -> None:
        self.check_web()
        self.assert_stopped()

    def test_a_wrong_web_answer_fails_and_stops_the_server(self) -> None:
        missing = INDEX + b'<script src="/assets/gone.js"></script>'
        chunk = ASSETS | {"assets/chunk.js": b"chunk"}
        css_only = ASSETS | {"index.html": b'<link href="/assets/app.css">'}
        script_only = ASSETS | {"index.html": b'<script src="/assets/app.js"></script>'}
        for message, case in (
            ("/assets/app.js answered 200 and differs", {"served": ASSETS | {"assets/app.js": b"stale"}}),
            (
                "/assets/gone.js .* differs",
                {
                    "served": ASSETS | {"index.html": missing},
                    "wheel": {"index.html": missing}
                    | {name: body for name, body in ASSETS.items() if name != "index.html"},
                },
            ),
            ("/assets/chunk.js .* differs", {"served": chunk | {"assets/chunk.js": b"stale"}, "wheel": chunk}),
            ("not the index.html of the wheel", {"served": ASSETS | {"index.html": INDEX + b"<!-- old -->"}}),
            ("links no .js file", {"served": css_only, "wheel": css_only}),
            ("links no .css file", {"served": script_only, "wheel": script_only}),
            ("reports version 1.10.1", {"health": [503, {"status": "degraded", "version": "1.10.1"}]}),
            ("/api/health answered 200", {"health": [200, {"status": "degraded", "version": VERSION}]}),
            ("/api/health answered 503", {"health": [503, {"status": "ok", "version": VERSION}]}),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.check_web(**case)
            self.assert_stopped()

    def test_a_web_server_that_does_not_start_fails(self) -> None:
        def command(_: int) -> list:
            return self.stub("raise SystemExit('no uvicorn')")

        wheel = self.root / "empty.whl"
        with ZipFile(wheel, "w"):
            pass
        with self.assertRaisesRegex(ValueError, "(?s)exited with code 1.*no uvicorn"):
            smoke.check_web(command, wheel, VERSION, cwd=self.root, env=self.env)

    def test_a_wrong_mcp_answer_fails_and_stops_the_server(self) -> None:
        self.check_mcp(2, "one", "two")
        self.assert_stopped()
        for message, tools, names, protocol in (
            ("lists 2 tools, the docs state 24", 24, ("one", "two"), "same"),
            ("lists 2 tools, the docs state 1", 1, ("one", "two"), "same"),
            ("lists 1 tools, the docs state 2", 2, ("one", "one"), "same"),
            ("answers protocol 1999-01-01", 2, ("one", "two"), "1999-01-01"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.check_mcp(tools, *names, protocol=protocol)
            self.assert_stopped()

    def app_responses(self) -> dict:
        resource = {"uri": smoke.REVIEW_APP_URI, "mimeType": smoke.REVIEW_APP_MIME_TYPE}
        return {
            "tools/list": {
                "tools": [{"name": "review_change", "_meta": {"ui": {"resourceUri": smoke.REVIEW_APP_URI}}}]
            },
            "resources/list": {"resources": [resource]},
            "resources/read": {"contents": [resource | {"text": APP_HTML}]},
            "tools/call": {"content": [{"type": "text", "text": "Baseline unavailable. Policy: advisory."}]},
        }

    def test_mcp_review_app_is_checked_over_stdio_with_a_text_only_client(self) -> None:
        (self.root / "mcp-app.json").write_text(json.dumps(self.app_responses()))
        self.check_mcp(1, review_html=APP_HTML)
        requests = [json.loads(line) for line in (self.root / "mcp-requests.jsonl").read_text().splitlines()]
        self.assertEqual(requests[0]["params"]["capabilities"], {})
        self.assertEqual(
            [request["method"] for request in requests],
            ["initialize", "notifications/initialized", "tools/list", "resources/list", "resources/read", "tools/call"],
        )
        self.assertEqual(requests[4]["params"], {"uri": smoke.REVIEW_APP_URI})
        self.assertEqual(requests[5]["params"]["name"], "review_change")
        self.assert_stopped()

    def test_mcp_review_app_must_match_the_installed_resource_and_return_text(self) -> None:
        responses = self.app_responses()
        listed = responses["resources/list"]["resources"][0]
        read = responses["resources/read"]["contents"][0]
        cases = [
            ("tools/list", {"tools": [{"name": "review_change"}]}, "does not link to its app"),
            ("resources/list", {"resources": []}, "does not list the review app"),
            ("resources/list", {"resources": [listed | {"mimeType": "text/plain"}]}, "MIME type"),
            ("resources/read", {"contents": [read | {"text": "stale"}]}, "differs from the installed review app"),
            ("resources/read", {"contents": [read | {"uri": "ui://bad"}]}, "differs from the installed review app"),
            (
                "resources/read",
                {"contents": [read | {"mimeType": "text/plain"}]},
                "differs from the installed review app",
            ),
            ("tools/call", {"content": []}, "does not return a text summary"),
            ("tools/call", responses["tools/call"] | {"isError": True}, "does not return a text summary"),
        ]
        for method, payload, message in cases:
            with self.subTest(method=method, payload=payload), self.assertRaisesRegex(ValueError, message):
                (self.root / "mcp-app.json").write_text(json.dumps(responses | {method: payload}))
                self.check_mcp(1, review_html=APP_HTML)
            self.assert_stopped()

    def test_installed_mcp_review_app_is_required_from_version_1_13(self) -> None:
        environment = self.root / "venv"
        (environment / "bin").mkdir(parents=True)
        (environment / "bin/python").symlink_to(sys.executable)
        package = environment / "site-packages/cloudwright_mcp"
        (package / "static").mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "static/review-change.html").write_text(APP_HTML, encoding="utf-8")
        env = self.env | {"PYTHONPATH": str(package.parent)}
        for version in ("1.11.0", "1.12.0"):
            with self.subTest(version=version):
                self.assertIsNone(smoke.installed_review_app(self.root / "absent", version, cwd=self.root, env=env))
        for version in ("1.13.0", "1.13.0rc1", "2.0.0"):
            with self.subTest(version=version):
                self.assertEqual(smoke.installed_review_app(environment, version, cwd=self.root, env=env), APP_HTML)
        (package / "static/review-change.html").write_text("")
        with self.assertRaisesRegex(ValueError, "installed MCP review app is empty"):
            smoke.installed_review_app(environment, "1.13.0", cwd=self.root, env=env)

    def test_a_server_that_never_stops_sending_messages_meets_the_deadline(self) -> None:
        end = time.monotonic() + 20

        class NeverEmpty(queue.Queue):
            """A message always waits. It ends after 20 seconds, so that a missing deadline fails the test."""

            def get(self, block: bool = True, timeout: float | None = None) -> str:
                return "" if time.monotonic() > end else '{"jsonrpc": "2.0", "method": "notifications/message"}'

        with (
            patch.object(smoke.queue, "Queue", NeverEmpty),
            self.assertRaisesRegex(ValueError, "no answer to initialize in 3 seconds"),
        ):
            smoke.check_mcp(self.stub(MCP_STUB, "same"), 2, cwd=self.root, env=self.env, timeout=3)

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
        source = self.root / "test_release_metadata.py"
        source.write_text('    assert "31 tools in 4 groups" in readme\n')
        self.assertEqual(smoke.expected_tool_count(source), 31)
        # The real file must still state a count in the form that the script reads.
        self.assertGreater(smoke.expected_tool_count(), 0)
        (self.wheels / "unreviewed.whl").touch()
        with self.assertRaisesRegex(ValueError, "exactly the four"):
            smoke.wheel_files(self.wheels, VERSION)

    def test_a_wheel_must_declare_each_cloudwright_package_that_it_needs(self) -> None:
        for name, needs in smoke.NEEDS.items():
            for missing in needs:
                self.write_wheel(name, needs - {missing})
                with self.assertRaisesRegex(ValueError, f"^{name} does not declare that it needs {missing}$"):
                    smoke.wheel_files(self.wheels, VERSION)
            self.write_wheel(name, needs)
        self.assertEqual(len(smoke.wheel_files(self.wheels, VERSION)), 4)

    def test_ci_tests_the_wheels_after_the_verifier_and_before_the_upload(self) -> None:
        workflow = (smoke.REPOSITORY / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        upload = "- name: Save the verified distributions for the tag publisher"
        steps = (
            "release_wheels.py inspect",
            'smoke_release_wheels.py "$RUNNER_TEMP/ci-distributions/wheels"',
            upload,
        )
        positions = [workflow.index(text) for text in steps]
        self.assertEqual(positions, sorted(positions))
        release_step = workflow[positions[-1] :].split("\n      - ", 1)[0]
        self.assertIn("uses: actions/upload-artifact@", release_step)

    def test_the_checks_run_without_model_keys_or_import_paths(self) -> None:
        secrets = {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "b", "PYTHONPATH": "packages/core"}
        with patch.dict(os.environ, secrets | {"CLOUDWRIGHT_API_KEY_FILE": "c", "PYTHON_DOTENV_DISABLED": "0"}):
            env = smoke.clean_environment()
        self.assertFalse((secrets.keys() | {"CLOUDWRIGHT_API_KEY_FILE"}) & env.keys())
        self.assertEqual(env["PYTHON_DOTENV_DISABLED"], "1")


if __name__ == "__main__":
    unittest.main()
