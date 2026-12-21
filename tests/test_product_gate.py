"""Exercise the stacked product surfaces against each checkout's actual code."""

import hashlib
import json
import os
import shutil
import site
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "packages/web/frontend"
PACKAGES = ("core", "cli", "web", "mcp")
VERSION = "2.0.0"
ACTION_CASES = (
    "test_actual_composite_steps_create_and_update_once",
    "test_read_only_or_stale_delivery_keeps_summary",
    "test_composite_wires_guard_and_upload_to_the_redacted_report",
    "test_candidate_workflows_assess_json_with_read_only_tokens",
    "test_candidate_artifact_identifies_its_run_attempt",
    "test_candidate_assesses_labeled_pairs",
    "test_candidate_preserves_redacted_review_when_pricing_fails",
    "test_trusted_publisher_accepts_a_real_candidate_artifact",
    "test_dispatch_assesses_an_uncommitted_generated_spec",
    "test_discovery",
    "test_custom_budget",
    "test_dispatch_uses_tracked_policy_with_a_local_comparison_spec",
    "test_head_only_cost_distinguishes_a_complete_total_and_a_partial_subtotal",
)
BROWSER_CASES = {
    "App.tsx": "",
    "ArchitectureDiagram.tsx": (
        r"diagram-integrity\.spec\.ts|open, edit|finding|compare files|unknown instance|international"
        r"|pending module addition|standards results and in-flight checks|failed standards recheck"
        r"|dragging a node keeps pricing"
    ),
    "diagram-integrity.spec.ts": r"diagram-integrity\.spec\.ts",
    "CompliancePanel.tsx": "compliance reports|installing a model update",
    "CostTable.tsx": "open, edit|cost|pricing|estimate|quote|priced|catalog outage|unknown instance",
    "ExportPanel.tsx": "open, edit, undo, recheck, download and reopen|pending exports",
    "NodeSidePanel.tsx": (
        "open, edit|finding filter|late cost|unknown instance|international|out-of-range configuration"
    ),
    "PlanPanel.tsx": "model update drops a plan|price refresh preserves a running plan|pending plan cannot overwrite",
    "ReviewPanel.tsx": "finding|compare files|paired|price refresh|model update",
    "SpecPanel.tsx": "open, edit|international|YAML panel|quote together|YAML byte limit",
    "SummaryBar.tsx": "",
    "ValidationPanel.tsx": (
        "open, edit|late cost|installing a model update|compliance reports|validation results belong"
    ),
    "pricingOptions.ts": "cost|pricing|estimate|quote|priced",
    "playwright.config.mjs": "",
}
RELEASE_TOOLS = {
    "scripts/check_release_features.py",
    "scripts/public_upgrade_wheels.py",
    "scripts/rehearse_major_upgrade.py",
    "scripts/release_acceptance.py",
    "scripts/release_wheels.py",
    "scripts/test_release_candidate.py",
}
RELEASE_TESTS = ("test_release_wheels.py", "test_release_acceptance.py", "test_public_upgrade_wheels.py")
VERSION_MARKERS = {
    "packages/core/cloudwright/__init__.py",
    "packages/cli/cloudwright_cli/__init__.py",
    "packages/web/cloudwright_web/__init__.py",
    "packages/mcp/cloudwright_mcp/__init__.py",
    "server.json",
}
UNNEEDED_ENV = (
    "PYTHONPATH",
    "CLOUDWRIGHT_API_KEY",
    "CLOUDWRIGHT_REQUIRE_AUTH",
    "CLOUDWRIGHT_LLM_PROVIDER",
    "ANTHROPIC_AUTH_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_ACTIONS",
)


@pytest.fixture
def offline(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return {key: value for key, value in os.environ.items() if key not in UNNEEDED_ENV} | {
        "HOME": str(home),
        "PYTHONUSERBASE": site.getuserbase(),
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "ANTHROPIC_API_KEY": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "AWS_EC2_METADATA_DISABLED": "true",
        "NPM_CONFIG_CACHE": os.environ.get("NPM_CONFIG_CACHE", str(Path.home() / ".npm")),
        "NPM_CONFIG_OFFLINE": "true",
        "PIP_NO_INDEX": "1",
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / "Library/Caches/ms-playwright")
        ),
    }


def execute(command, offline, *, cwd=ROOT, timeout=120):
    result = subprocess.run(command, env=offline, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    print(result.stdout)
    print(result.stderr, file=sys.stderr)
    assert result.returncode == 0, f"Failed command: {command}"
    return result.stdout


@pytest.fixture(scope="session")
def gate_scope():
    diff = subprocess.check_output(["git", "diff", "--name-only", "-z", "HEAD"], cwd=ROOT)
    changed = {os.fsdecode(name) for name in diff.split(b"\0") if name}
    return changed, {category(path) for path in changed} or {"all"}


def category(path):
    if path.startswith((".github/actions/", ".github/workflows/")):
        return "actions"
    if path in RELEASE_TOOLS:
        return "release"
    if path in VERSION_MARKERS:
        return "metadata"
    if path == "packages/cli/cloudwright_cli/commands/cost.py":
        return "cli"
    if path == "packages/core/cloudwright/spec.py":
        return "schema"
    if path.startswith("packages/web/frontend/") and Path(path).suffix in {".ts", ".tsx", ".css", ".mjs"}:
        return "browser"
    return "all"


def prepare_frontend(offline):
    seed = ROOT / "node_modules"
    stamp = seed / ".cloudwright-product-gate-lock"
    expected = hashlib.sha256(
        (FRONTEND / "package.json").read_bytes() + (FRONTEND / "package-lock.json").read_bytes()
    ).hexdigest()
    if not (stamp.is_file() and stamp.read_text().strip() == expected and (seed / ".bin/playwright").is_file()):
        execute(["npm", "ci", "--offline", "--no-audit", "--no-fund"], offline, cwd=FRONTEND, timeout=240)


def test_workflows_release_helpers_and_schema(offline, gate_scope):
    _, groups = gate_scope
    if groups == {"browser"}:
        pytest.skip("Only frontend behavior is affected")
    source = offline | {"PYTHONPATH": os.pathsep.join(str(ROOT / "packages" / package) for package in PACKAGES)}
    execute(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import cloudwright,sys; "
            "assert Path(cloudwright.__file__).resolve().is_relative_to(Path(sys.argv[1]))",
            str(ROOT),
        ],
        source,
    )
    if groups & {"all", "actions", "release"}:
        execute(
            ["actionlint", "-color=false", *sorted(str(path) for path in (ROOT / ".github/workflows").glob("*.yml"))],
            source,
        )
    if groups & {"all", "metadata", "schema"}:
        paths = []
        if groups & {"all", "schema"}:
            paths.append("packages/core/tests/test_spec.py")
        if groups & {"all", "metadata"}:
            paths.append("packages/core/tests/test_release_metadata.py")
        execute([sys.executable, "-m", "pytest", "-xq", *paths], source)
        execute([sys.executable, "scripts/check_version_sync.py", VERSION], source)
    if groups & {"all", "release"}:
        for test in RELEASE_TESTS:
            execute([sys.executable, "-m", "unittest", "discover", "-s", "scripts", "-p", test], source)
    if groups & {"all", "cli"}:
        execute([sys.executable, "-m", "pytest", "-xq", "packages/cli/tests/test_design_requirements_cli.py"], source)


def stage_frontend(offline, tmp_path):
    prepare_frontend(offline)
    execute(["npm", "run", "build"], offline, cwd=FRONTEND)

    # Package the actual TypeScript output for this checkout. A change in emitted
    # bytes does not fail the test by itself: the editor must serve and use them.
    web_stage = tmp_path / "web"
    shutil.copytree(
        ROOT / "packages/web", web_stage, ignore=shutil.ignore_patterns("frontend", "static", "__pycache__", "dist")
    )
    shutil.copytree(FRONTEND / "dist", web_stage / "cloudwright_web/static")
    return web_stage


def browser_against_mutant(offline, tmp_path, changed):
    web_stage = stage_frontend(offline, tmp_path)
    sources = [ROOT / "packages" / package for package in PACKAGES if package != "web"] + [web_stage]
    runtime = offline | {
        "PYTHONPATH": os.pathsep.join(map(str, sources)),
        "CLOUDWRIGHT_TRUST_PROXY": "1",
        "CLOUDWRIGHT_BROWSER_OUTPUT": str(tmp_path / "browser"),
    }
    patterns = [BROWSER_CASES.get(Path(path).name, "") for path in changed]
    command = ["npm", "run", "test:e2e"]
    if patterns and all(patterns):
        command += ["--", "--grep", "|".join(f"(?:{value})" for value in patterns)]
    with socket.socket() as listener, (tmp_path / "uvicorn.log").open("w+") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        runtime["CLOUDWRIGHT_TEST_URL"] = f"http://127.0.0.1:{listener.getsockname()[1]}"
        descriptor = listener.fileno()
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "cloudwright_web.app:app", "--fd", str(descriptor)],
            cwd=tmp_path,
            env=runtime,
            pass_fds=(descriptor,),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(100):
                if server.poll() is not None:
                    log.seek(0)
                    pytest.fail(log.read())
                try:
                    with urlopen(runtime["CLOUDWRIGHT_TEST_URL"], timeout=1) as response:
                        assert response.read() == (FRONTEND / "dist/index.html").read_bytes()
                    break
                except (URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                pytest.fail("Loopback editor did not start")
            execute(command, runtime, cwd=FRONTEND, timeout=240)
        finally:
            server.terminate()
            server.wait(timeout=10)


def run_actions(installed, runtime, *, complete, test_site=None):
    runner = [str(installed), "-m", "pytest"]
    if test_site is not None:
        # Keep application imports inside the clean wheel environment. Only
        # append the prepared test tooling after that environment's packages.
        runner = [
            str(installed),
            "-c",
            "import sys; sys.path.append(sys.argv.pop(1)); "
            "from pytest import main; raise SystemExit(main(sys.argv[1:]))",
            str(test_site),
        ]
    action = [*runner, "-xq", ".github/actions/cloudwright-pr-comment/tests"]
    if not complete:
        action += ["-k", " or ".join(ACTION_CASES)]
    execute(action, runtime, timeout=420)
    execute([*runner, "-xq", ".github/actions/cloudwright/tests"], runtime)


def installed_action_runtime(offline, installed, tmp_path):
    return offline | {
        "PATH": str(installed.parent) + os.pathsep + offline.get("PATH", os.defpath),
        "CLOUDWRIGHT_CHECK_CANDIDATE": "1",
        "CLOUDWRIGHT_CHECK_FIXTURES": str(ROOT / "examples/change-review"),
        "CLOUDWRIGHT_RELEASE_ARTIFACTS": str(tmp_path / "evidence"),
    }


def test_built_wheels_actions_and_browser(offline, tmp_path, gate_scope):
    changed, groups = gate_scope
    if groups in ({"metadata"}, {"cli"}):
        pytest.skip("The source checks cover this change")
    if groups == {"browser"}:
        browser_against_mutant(offline, tmp_path, changed)
        return
    if groups == {"actions"} and offline.get("CLOUDWRIGHT_ACTION_TEST_INSTALL"):
        candidate = Path(offline["CLOUDWRIGHT_ACTION_TEST_INSTALL"]).resolve(strict=True)
        manifest = json.loads((candidate / "manifest.json").read_text())
        revision = manifest["revision"]
        assert manifest["version"] == VERSION
        execute(["git", "diff", "--exit-code", revision, "HEAD", "--", "packages"], offline)
        execute(["git", "diff", "--exit-code", "HEAD", "--", "packages"], offline)
        execute(
            [
                sys.executable,
                "scripts/release_wheels.py",
                "verify",
                "--revision",
                revision,
                "--version",
                VERSION,
                str(candidate),
            ],
            offline,
        )
        installed = candidate / "installed/bin/python"
        run_actions(
            installed,
            installed_action_runtime(offline, installed, tmp_path),
            complete=False,
            test_site=Path(pytest.__file__).resolve().parents[1],
        )
        return
    all_surfaces = "all" in groups
    web_stage = stage_frontend(offline, tmp_path) if groups != {"actions"} else ROOT / "packages/web"
    built = FRONTEND / "dist"
    candidate = tmp_path / "candidate"
    wheels = candidate / "wheels"
    wheels.mkdir(parents=True)
    for package in PACKAGES:
        source = web_stage if package == "web" else ROOT / "packages" / package
        execute(
            [sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(wheels), str(source)],
            offline,
        )
    revision = execute(["git", "rev-parse", "HEAD"], offline).strip()
    release = [sys.executable, "scripts/release_wheels.py"]
    exact = ["--version", VERSION, "--revision", revision, str(candidate)]
    if groups != {"actions"}:
        execute([*release, "inspect", *exact, "--frontend", str(built)], offline)
        execute([*release, "verify", *exact], offline)

    # Use locally installed third-party dependencies. The smoke script checks
    # that all four application packages import from this wheel install.
    venv = tmp_path / "installed"
    execute([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(venv)], offline)
    installed = venv / "bin/python"
    # MCP stdio launches the installed CLI with a smaller environment. Keep
    # local dependencies visible even when it drops PYTHONUSERBASE.
    site_packages = Path(
        execute([str(installed), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], offline).strip()
    )
    (site_packages / "local-test-dependencies.pth").write_text(site.getusersitepackages() + "\n")
    execute(
        [
            sys.executable,
            "-m",
            "pip",
            "--python",
            str(installed),
            "--isolated",
            "install",
            "--no-index",
            "--no-deps",
            "--force-reinstall",
            *sorted(str(path) for path in wheels.glob("*.whl")),
        ],
        offline,
    )
    runtime = installed_action_runtime(offline, installed, tmp_path)
    if groups & {"all", "actions", "schema"}:
        run_actions(installed, runtime, complete=all_surfaces)
    if groups == {"actions"}:
        return
    execute(
        [str(installed), str(ROOT / "scripts/check_release_features.py"), "--version", VERSION],
        runtime,
        cwd=tmp_path,
    )
    execute(
        [
            str(installed),
            str(ROOT / "scripts/test_release_candidate.py"),
            "--version",
            VERSION,
            "--frontend-build",
            str(built),
            "--browser",
        ],
        runtime,
        cwd=tmp_path,
        timeout=240,
    )
