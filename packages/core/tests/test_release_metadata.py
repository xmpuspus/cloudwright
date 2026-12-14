"""Release metadata must keep companion packages compatible with core."""

from __future__ import annotations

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

    assert "27 tools in 10 groups" in readme
    assert "27 tools across 10 groups" in reference
