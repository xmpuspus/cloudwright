"""Release metadata must keep companion packages compatible with core."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import cloudwright
import pytest
import yaml

REPOSITORY = Path(__file__).resolve().parents[3]


def _next_major(version: str) -> int:
    return int(version.split(".")[0]) + 1


def _has_companion_pin(dependencies, package, version):
    expected = {f">={version}", f"<{_next_major(version)}"}
    for dependency in dependencies:
        candidate = re.match(r"[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)(.*)", dependency)
        if candidate and re.sub(r"[-_.]+", "-", candidate[1].lower()) == package:
            bounds = candidate[2].split(",")
            if {bound.replace(" ", "").replace("\t", "") for bound in bounds} == expected:
                return True
    return False


def test_companion_packages_require_this_core_release():
    for package in ("cli", "web", "mcp"):
        metadata = tomllib.loads((REPOSITORY / f"packages/{package}/pyproject.toml").read_text())
        assert _has_companion_pin(metadata["project"]["dependencies"], "cloudwright-ai", cloudwright.__version__)


def test_standalone_mcp_package_installs_the_cli_launcher():
    metadata = tomllib.loads((REPOSITORY / "packages/mcp/pyproject.toml").read_text())

    assert _has_companion_pin(metadata["project"]["dependencies"], "cloudwright-ai-cli", cloudwright.__version__)


def test_mcp_inventory_documents_product_groups():
    repository_root = Path(__file__).parents[3]
    readme = (repository_root / "README.md").read_text()
    reference = (repository_root / "docs/mcp-reference.md").read_text()

    assert "31 tools in 12 groups" in readme
    assert "31 tools across 12 groups" in reference
    assert "### migration (3 tools)" in reference
    assert "### history (1 tool)" in reference
    assert "### patterns (1 tool)" in reference
    assert "### review (2 tools)" in reference


@pytest.fixture
def metadata_checkout(tmp_path):
    files = ["scripts/check_version_sync.py", "server.json"]
    for package in ("core", "cli", "web", "mcp"):
        module = "cloudwright" if package == "core" else f"cloudwright_{package}"
        files.extend([f"packages/{package}/pyproject.toml", f"packages/{package}/{module}/__init__.py"])
    for relative in files:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY / relative, target)
    return tmp_path


def _check(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/check_version_sync.py", *args],
        cwd=checkout,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize("version", ["1.11.0", "1.14.0", "2.0.0"])
def test_prepared_release_patch_produces_synchronized_metadata(metadata_checkout, version):
    checkout = metadata_checkout
    before = {path: path.read_bytes() for path in checkout.rglob("*") if path.is_file()}
    current = _check(checkout, f"v{cloudwright.__version__}")
    assert current.returncode == 0, current.stderr

    proposed = _check(checkout, "--bump", version)
    assert proposed.returncode == 0, proposed.stderr
    assert {path: path.read_bytes() for path in before} == before
    if proposed.stdout:
        subprocess.run(["git", "apply", "--check"], input=proposed.stdout, cwd=checkout, text=True, check=True)
        subprocess.run(["git", "apply"], input=proposed.stdout, cwd=checkout, text=True, check=True)
    verified = _check(checkout, version)
    assert verified.returncode == 0, verified.stderr
    core = tomllib.loads((checkout / "packages/core/pyproject.toml").read_text())
    extras = core["project"]["optional-dependencies"]
    assert f"cloudwright-ai-cli=={version}" in extras["cli"]
    assert {f"cloudwright-ai-cli=={version}", f"cloudwright-ai-web=={version}"} <= set(extras["web"])
    assert f"cloudwright-ai-mcp=={version}" in extras["mcp"]
    assert {f"cloudwright-ai-{name}=={version}" for name in ("cli", "web", "mcp")} <= set(extras["all"])
    for package in ("cli", "web", "mcp"):
        dependencies = tomllib.loads((checkout / f"packages/{package}/pyproject.toml").read_text())["project"][
            "dependencies"
        ]
        assert f"cloudwright-ai>={version},<{_next_major(version)}" in dependencies
    mcp = checkout / "packages/mcp/pyproject.toml"
    old_dependencies = tomllib.loads(before[mcp].decode())["project"]["dependencies"]
    new_dependencies = tomllib.loads(mcp.read_text())["project"]["dependencies"]
    assert f"cloudwright-ai-cli>={version},<{_next_major(version)}" in new_dependencies
    assert all(dependency in new_dependencies for dependency in old_dependencies if dependency.startswith("mcp"))
    registry = json.loads((checkout / "server.json").read_text())
    assert registry["version"] == version
    assert (
        next(item["version"] for item in registry["packages"] if item["identifier"] == "cloudwright-ai-mcp") == version
    )


@pytest.mark.parametrize(
    ("package", "distribution"),
    [("cli", "cloudwright-ai"), ("web", "cloudwright-ai"), ("mcp", "cloudwright-ai"), ("mcp", "cloudwright-ai-cli")],
)
@pytest.mark.parametrize("invalid", ["floor", "ceiling", "unbounded", "extra", "split-version", "newline"])
def test_bad_companion_ranges_fail(metadata_checkout, package, distribution, invalid):
    path = metadata_checkout / f"packages/{package}/pyproject.toml"
    version = cloudwright.__version__
    next_major = _next_major(version)
    original = f"{distribution}>={version},<{next_major}"
    source = path.read_text()
    current = next(
        pin
        for pin in tomllib.loads(source)["project"]["dependencies"]
        if _has_companion_pin([pin], distribution, version)
    )
    malformed = {
        "floor": f"{distribution}>=1.0.0,<{next_major}",
        "ceiling": f"{distribution}>={version},<{next_major + 1}",
        "unbounded": f"{distribution}>={version}",
        "extra": f"{original},!=9.0.0",
        "split-version": f"{distribution}>={version.replace('.', '. ', 1)},<{next_major}",
        "newline": f"{distribution}>={version},\\n<{next_major}",
    }[invalid]
    assert current in source
    path.write_text(source.replace(current, malformed), encoding="utf-8")
    result = _check(metadata_checkout, version)
    assert result.returncode == 1
    assert f"packages/{package}/pyproject.toml" in result.stderr
    assert repr(malformed.replace("\\n", "\n")) in result.stderr
    assert original in result.stderr


def test_bump_patch_rejects_ambiguous_literals_without_writing(metadata_checkout):
    path = metadata_checkout / "packages/core/cloudwright/__init__.py"
    text = path.read_text() + f'\n# Release name "{cloudwright.__version__}" also appears here.\n'
    path.write_text(text, encoding="utf-8")
    result = _check(metadata_checkout, "--bump", "2.1.0")
    assert result.returncode == 1
    assert "unambiguous quoted occurrences" in result.stderr
    assert result.stdout == ""
    assert path.read_text() == text


@pytest.mark.parametrize("arguments", [("",), ("--bump", "")])
def test_explicit_empty_version_is_invalid(metadata_checkout, arguments):
    result = _check(metadata_checkout, *arguments)
    assert result.returncode == 1
    assert "Expected a stable X.Y.Z version" in result.stderr


def test_bump_patch_preserves_a_missing_final_newline(metadata_checkout):
    path = metadata_checkout / "packages/core/cloudwright/__init__.py"
    path.write_text(f'__version__ = "{cloudwright.__version__}"')
    target = "2.0.1" if cloudwright.__version__ == "2.0.0" else "2.0.0"
    proposed = _check(metadata_checkout, "--bump", target)
    assert proposed.returncode == 0, proposed.stderr
    subprocess.run(["git", "apply"], input=proposed.stdout, cwd=metadata_checkout, text=True, check=True)
    assert path.read_text() == f'__version__ = "{target}"'


@pytest.mark.parametrize("field", ["server", "package"])
def test_mcp_registry_versions_are_checked_independently(metadata_checkout, field):
    path = metadata_checkout / "server.json"
    registry = json.loads(path.read_text())
    if field == "server":
        registry["version"] = "9.0.0"
    else:
        next(item for item in registry["packages"] if item["identifier"] == "cloudwright-ai-mcp")["version"] = "9.0.0"
    path.write_text(json.dumps(registry))
    result = _check(metadata_checkout)
    assert result.returncode == 1
    assert "server.json" in result.stderr and "9.0.0" in result.stderr


def test_mcp_registry_matches_by_package_identity(metadata_checkout):
    path = metadata_checkout / "server.json"
    registry = json.loads(path.read_text())
    registry["packages"].insert(0, {"identifier": "unrelated", "version": cloudwright.__version__})
    path.write_text(json.dumps(registry))
    current = _check(metadata_checkout)
    assert current.returncode == 0, current.stderr
    target = "2.0.1" if cloudwright.__version__ == "2.0.0" else "2.0.0"
    proposed = _check(metadata_checkout, "--bump", target)
    assert proposed.returncode == 0, proposed.stderr
    subprocess.run(["git", "apply"], input=proposed.stdout, cwd=metadata_checkout, text=True, check=True)
    changed = json.loads(path.read_text())
    assert changed["packages"][0]["version"] == cloudwright.__version__
    assert changed["packages"][1]["version"] == target


@pytest.mark.parametrize(
    "change", ["static", "path", "concatenated", "version-alias", "docstring", "annotated", "alias", "deletion"]
)
def test_checker_rejects_divergent_hatch_version_sources(metadata_checkout, change):
    if change in {"concatenated", "version-alias", "docstring", "annotated", "alias", "deletion"}:
        package = metadata_checkout / "packages/cli/cloudwright_cli/__init__.py"
        major, rest = cloudwright.__version__.split(".", 1)
        original = package.read_text()
        content = {
            "concatenated": f'__version__ = "{major}" ".{rest}"\n',
            "version-alias": 'VERSION = "9.0.0"\n' + original,
            "docstring": '"""Example\n__version__ = "9.0.0"\n"""\n' + original,
            "annotated": original + '\n__version__: str = "9.0.0"\n',
            "alias": original + "\nfrom cloudwright import __name__ as __version__\n",
            "deletion": original + "\ndel __version__\n",
        }[change]
        package.write_text(content)
    else:
        package = metadata_checkout / "packages/cli/pyproject.toml"
        source = package.read_text()
        if change == "static":
            source = source.replace('dynamic = ["version"]', 'version = "0.0.1"')
        else:
            source = source.replace('path = "cloudwright_cli/__init__.py"', 'path = "other_version.py"')
        package.write_text(source)
    result = _check(metadata_checkout)
    assert result.returncode == 1
    assert "Hatch" in result.stderr or "assign __version__" in result.stderr


def test_accepts_explicit_default_hatch_version_source(metadata_checkout):
    path = metadata_checkout / "packages/cli/pyproject.toml"
    path.write_text(path.read_text().replace("[tool.hatch.version]", '[tool.hatch.version]\nsource = "regex"'))
    process = _check(metadata_checkout)
    assert process.returncode == 0, process.stderr


def test_checks_the_distribution_that_the_mcp_registry_references(metadata_checkout):
    path = metadata_checkout / "packages/mcp/pyproject.toml"
    path.write_text(path.read_text().replace('name = "cloudwright-ai-mcp"', 'name = "cloudwright-ai-mcp-preview"'))
    process = _check(metadata_checkout)
    assert process.returncode == 1
    assert "packages/mcp/pyproject.toml must publish the distribution cloudwright-ai-mcp" in process.stderr


def test_malformed_hatch_table_has_a_path_specific_error(metadata_checkout):
    path = metadata_checkout / "packages/cli/pyproject.toml"
    path.write_text(
        path.read_text().replace(
            '[tool.hatch.version]\npath = "cloudwright_cli/__init__.py"', "[tool.hatch]\nversion = false"
        )
    )
    process = _check(metadata_checkout)
    assert process.returncode == 1
    assert "packages/cli/pyproject.toml version must be a TOML table" in process.stderr


def test_bump_patch_preserves_crlf(metadata_checkout):
    cli = metadata_checkout / "packages/cli/cloudwright_cli/__init__.py"
    cli.write_bytes(cli.read_bytes().replace(b"\n", b"\r\n"))
    target = "2.0.1" if cloudwright.__version__ == "2.0.0" else "2.0.0"
    proposed = subprocess.run(
        [sys.executable, "scripts/check_version_sync.py", "--bump", target],
        cwd=metadata_checkout,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "apply"], input=proposed.stdout, cwd=metadata_checkout, check=True
    )
    assert f'__version__ = "{target}"\r\n'.encode() in cli.read_bytes()


def test_bump_patch_preserves_a_unicode_separator_in_a_comment(metadata_checkout):
    cli = metadata_checkout / "packages/cli/cloudwright_cli/__init__.py"
    comment = f"# A Unicode separator {chr(0x2028)} within this Git line\n"
    cli.write_text(comment + cli.read_text())
    target = "2.0.1" if cloudwright.__version__ == "2.0.0" else "2.0.0"
    proposed = _check(metadata_checkout, "--bump", target)
    assert proposed.returncode == 0, proposed.stderr
    subprocess.run(["git", "apply"], input=proposed.stdout, cwd=metadata_checkout, text=True, check=True)
    assert cli.read_text().startswith(comment)
    assert f'__version__ = "{target}"' in cli.read_text()


def test_companion_requirements_must_be_an_array(metadata_checkout):
    path = metadata_checkout / "packages/cli/pyproject.toml"
    source = path.read_text()
    start = source.index("dependencies = [")
    stop = source.index("\n]", start) + len("\n]")
    pin = f"cloudwright-ai>={cloudwright.__version__},<{_next_major(cloudwright.__version__)}"
    path.write_text(source[:start] + f'dependencies = {{ "{pin}" = true }}' + source[stop:])
    result = _check(metadata_checkout)
    assert result.returncode == 1
    assert "must be an array" in result.stderr


def test_bump_with_an_equivalent_hatch_path_and_escaped_pin(metadata_checkout):
    path = metadata_checkout / "packages/cli/pyproject.toml"
    source = path.read_text().replace('path = "cloudwright_cli/__init__.py"', 'path = "./cloudwright_cli/__init__.py"')
    current = cloudwright.__version__
    source = source.replace(f"cloudwright-ai>={current},<", f"cloudwright-ai>={current},\\t<")
    path.write_text(source)
    target = "2.0.1" if current == "2.0.0" else "2.0.0"
    proposed = _check(metadata_checkout, "--bump", target)
    assert proposed.returncode == 0, proposed.stderr
    subprocess.run(["git", "apply"], input=proposed.stdout, cwd=metadata_checkout, text=True, check=True)
    assert _check(metadata_checkout, target).returncode == 0


def test_publisher_can_call_every_ci_job_with_its_requested_permissions():
    workflows = REPOSITORY / ".github/workflows"
    caller = yaml.safe_load((workflows / "publish.yml").read_text())
    ci = yaml.safe_load((workflows / "ci.yml").read_text())
    grant = caller["jobs"]["test"].get("permissions", caller["permissions"])
    levels = {"none": 0, "read": 1, "write": 2}
    for job, settings in ci["jobs"].items():
        for scope, requested in settings.get("permissions", {}).items():
            assert levels[grant.get(scope, "none")] >= levels[requested], (job, scope)


@pytest.mark.parametrize(
    ("failure", "expected_status", "attempts"),
    [("lag", 0, 2), ("missing", 1, 7), ("mismatch", 1, 1)],
)
def test_public_install_waits_only_for_index_propagation(tmp_path, failure, expected_status, attempts):
    workflow = yaml.safe_load((REPOSITORY / ".github/workflows/publish.yml").read_text())
    command = next(
        step["run"] for step in workflow["jobs"]["publish"]["steps"] if "pip download" in step.get("run", "")
    )
    stubs = r"""
    sleep() { :; }
    python() {
      case "$*" in
        *release_wheels.py\ pypi*) echo verify >> "$RUNNER_TEMP/calls" ;;
        *pip\ download*)
          echo download >> "$RUNNER_TEMP/calls"
          if [[ "$FAILURE" == mismatch ]]; then echo "ERROR: HASH MISMATCH" >&2; return 1; fi
          if [[ "$FAILURE" == lag && $(grep -c download "$RUNNER_TEMP/calls") -gt 1 ]]; then return 0; fi
          echo "ERROR: No matching distribution found for cloudwright-ai==2.0.0" >&2
          return 1 ;;
        *smoke_release_wheels.py*) echo smoke >> "$RUNNER_TEMP/calls" ;;
        *) return 90 ;;
      esac
    }
    """
    result = subprocess.run(
        ["bash", "-e", "-c", stubs + command],
        cwd=REPOSITORY,
        env={**os.environ, "FAILURE": failure, "RUNNER_TEMP": str(tmp_path), "GITHUB_STEP_SUMMARY": os.devnull},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == expected_status, result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["verify"] + ["download"] * attempts + (
        ["smoke"] if expected_status == 0 else []
    )


def test_ci_checks_the_workflow_tag_version(metadata_checkout):
    workflow = yaml.safe_load((REPOSITORY / ".github/workflows/ci.yml").read_text())
    command = next(
        step["run"]
        for step in workflow["jobs"]["version-sync"]["steps"]
        if "check_version_sync.py" in step.get("run", "")
    )
    other = "v2.0.1" if cloudwright.__version__ == "2.0.0" else "v2.0.0"
    for ref_type, ref_name, code in (
        ("tag", f"v{cloudwright.__version__}", 0),
        ("tag", other, 1),
        ("branch", "main", 0),
    ):
        run = subprocess.run(
            ["bash", "-e", "-c", command],
            cwd=metadata_checkout,
            capture_output=True,
            text=True,
            env=os.environ | {"GITHUB_REF_TYPE": ref_type, "GITHUB_REF_NAME": ref_name},
        )
        assert run.returncode == code
        if code:
            assert "Version mismatch" in run.stderr


def test_v2_rejects_stale_1x_ceilings(metadata_checkout):
    proposal = _check(metadata_checkout, "--bump", "2.0.0")
    assert proposal.returncode == 0, proposal.stderr
    if proposal.stdout:
        subprocess.run(["git", "apply"], input=proposal.stdout, cwd=metadata_checkout, text=True, check=True)
    path = metadata_checkout / "packages/mcp/pyproject.toml"
    text = path.read_text()
    for distribution in ("cloudwright-ai", "cloudwright-ai-cli"):
        text = text.replace(f"{distribution}>=2.0.0,<3", f"{distribution}>=2.0.0,<2")
    path.write_text(text, encoding="utf-8")

    result = _check(metadata_checkout, "2.0.0")

    assert result.returncode == 1
    assert "'cloudwright-ai>=2.0.0,<2'; expected 'cloudwright-ai>=2.0.0,<3'" in result.stderr
    assert "'cloudwright-ai-cli>=2.0.0,<2'; expected 'cloudwright-ai-cli>=2.0.0,<3'" in result.stderr


def test_core_web_extra_must_include_both_exact_companion_pins(metadata_checkout):
    path = metadata_checkout / "packages/core/pyproject.toml"
    version = cloudwright.__version__
    text = path.read_text().replace(
        f'web = ["cloudwright-ai-cli=={version}", "cloudwright-ai-web=={version}"]',
        f'web = ["cloudwright-ai-web=={version}"]',
    )
    path.write_text(text, encoding="utf-8")

    result = _check(metadata_checkout, version)

    assert result.returncode == 1
    assert "extra [web] must declare exactly one cloudwright-ai-cli dependency (found 0)" in result.stderr
