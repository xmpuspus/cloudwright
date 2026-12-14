"""Release metadata must keep companion packages compatible with core."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import cloudwright
import pytest

REPOSITORY = Path(__file__).resolve().parents[3]


def _next_major(version: str) -> int:
    return int(version.split(".")[0]) + 1


def test_companion_packages_require_this_core_release():
    expected = f"cloudwright-ai>={cloudwright.__version__},<{_next_major(cloudwright.__version__)}"

    for package in ("cli", "web", "mcp"):
        metadata = tomllib.loads((REPOSITORY / f"packages/{package}/pyproject.toml").read_text())
        assert expected in metadata["project"]["dependencies"]


def test_standalone_mcp_package_installs_the_cli_launcher():
    metadata = tomllib.loads((REPOSITORY / "packages/mcp/pyproject.toml").read_text())

    assert (
        f"cloudwright-ai-cli>={cloudwright.__version__},<{_next_major(cloudwright.__version__)}"
        in metadata["project"]["dependencies"]
    )


def test_mcp_inventory_documents_the_migration_group():
    repository_root = Path(__file__).parents[3]
    readme = (repository_root / "README.md").read_text()
    reference = (repository_root / "docs/mcp-reference.md").read_text()

    assert "24 tools in 10 groups" in readme
    assert "24 tools across 10 groups" in reference
    assert "### migration (2 tools)" in reference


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
@pytest.mark.parametrize("invalid", ["floor", "ceiling", "unbounded", "extra", "split-version"])
def test_bad_companion_ranges_fail(metadata_checkout, package, distribution, invalid):
    path = metadata_checkout / f"packages/{package}/pyproject.toml"
    version = cloudwright.__version__
    next_major = _next_major(version)
    original = f"{distribution}>={version},<{next_major}"
    malformed = {
        "floor": f"{distribution}>=1.0.0,<{next_major}",
        "ceiling": f"{distribution}>={version},<{next_major + 1}",
        "unbounded": f"{distribution}>={version}",
        "extra": f"{original},!=9.0.0",
        "split-version": f"{distribution}>={version.replace('.', '. ', 1)},<{next_major}",
    }[invalid]
    path.write_text(path.read_text().replace(original, malformed), encoding="utf-8")
    result = _check(metadata_checkout, version)
    assert result.returncode == 1
    assert f"packages/{package}/pyproject.toml" in result.stderr
    assert malformed in result.stderr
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
    proposed = _check(metadata_checkout, "--bump", "2.0.0")
    assert proposed.returncode == 0, proposed.stderr
    subprocess.run(["git", "apply"], input=proposed.stdout, cwd=metadata_checkout, text=True, check=True)
    assert path.read_text() == '__version__ = "2.0.0"'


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
