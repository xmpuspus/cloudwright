#!/usr/bin/env python3
"""Record the release's four tested wheels and compare them to public readbacks."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from email.parser import BytesParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen
from zipfile import ZipFile

PACKAGES = {
    "cloudwright-ai": (
        "cloudwright/__init__.py",
        "cloudwright/data/catalog.db",
        "cloudwright/data/compliance_controls.yaml",
        "cloudwright/data/templates/three_tier_web.yaml",
        "cloudwright/data/migration_packs/ph_telco.yaml",
        "cloudwright/data/migration_demos/ph_telco/project.yaml",
        "cloudwright/data/migration_demos/ph_telco/evidence.yaml",
        "cloudwright/exporter/terraform/__init__.py",
    ),
    "cloudwright-ai-cli": ("cloudwright_cli/main.py",),
    "cloudwright-ai-web": ("cloudwright_web/app.py", "cloudwright_web/static/index.html"),
    "cloudwright-ai-mcp": ("cloudwright_mcp/server.py", "cloudwright_mcp/tools/review.py"),
}
STATIC = "cloudwright_web/static/"
MCP_NAME = "io.github.xmpuspus/cloudwright"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_paths(candidate: Path, version: str) -> dict[str, Path]:
    paths = {name: candidate / "wheels" / f"{name.replace('-', '_')}-{version}-py3-none-any.whl" for name in PACKAGES}
    if set(paths.values()) != set((candidate / "wheels").iterdir()):
        raise ValueError("Candidate must contain exactly the four Cloudwright wheels for the requested version")
    return paths


def directory_bytes(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()
    }


def inspect_archive(name: str, version: str, path: Path, frontend: dict[str, bytes]) -> None:
    with ZipFile(path) as wheel:
        entries = wheel.namelist()
        if len(entries) != len(set(entries)):
            raise ValueError(f"{path.name} contains duplicate archive entries")
        missing = set(PACKAGES[name]) - set(entries)
        if missing:
            raise ValueError(f"{path.name} is missing {', '.join(sorted(missing))}")
        metadata_path = f"{name.replace('-', '_')}-{version}.dist-info/METADATA"
        metadata = BytesParser().parsebytes(wheel.read(metadata_path))
        if (metadata["Name"], metadata["Version"]) != (name, version):
            raise ValueError(f"{path.name} package metadata does not match {name} {version}")
        if name == "cloudwright-ai-web":
            packaged = {
                entry.removeprefix(STATIC): wheel.read(entry)
                for entry in entries
                if entry.startswith(STATIC) and not entry.endswith("/")
            }
            if packaged != frontend:
                raise ValueError(f"{path.name} static assets differ from the locked frontend build")
        if name == "cloudwright-ai-mcp" and f"mcp-name: {MCP_NAME}" not in metadata.get_payload():
            raise ValueError(f"{path.name} is missing its package ownership marker")


def candidate_manifest(paths: dict[str, Path], version: str, revision: str) -> dict:
    return {
        "schema": 1,
        "version": version,
        "revision": revision,
        "wheels": {name: {"filename": path.name, "sha256": sha256(path)} for name, path in paths.items()},
    }


def record_candidate(candidate: Path, version: str, revision: str, frontend: Path) -> None:
    paths = wheel_paths(candidate, version)
    assets = directory_bytes(frontend)
    for name, path in paths.items():
        inspect_archive(name, version, path, assets)
    manifest = candidate_manifest(paths, version, revision)
    (candidate / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Candidate wheel SHA-256 digests at `{revision}`\n")
    for wheel in manifest["wheels"].values():
        print(f"- `{wheel['sha256']}` `{wheel['filename']}`")


def verify_candidate(candidate: Path, version: str, revision: str) -> dict[str, Path]:
    paths = wheel_paths(candidate, version)
    recorded = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
    if candidate_manifest(paths, version, revision) != recorded:
        raise ValueError("Candidate bytes, version, or source revision differ from the tested manifest")
    return paths


def fetch_record(url: str, *, wait_for_version: bool) -> dict | None:
    for delay in (0, 1, 2, 4, 8, 16):
        time.sleep(delay)
        try:
            with urlopen(url, timeout=10) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 404:
                if not wait_for_version or delay == 16:
                    return None
            elif exc.code not in {429, 500, 502, 503, 504} or delay == 16:
                raise
        except (URLError, TimeoutError):
            if delay == 16:
                raise
    raise RuntimeError(f"Could not read {url}")


def verify_pypi_record(name: str, path: Path, version: str, record: dict) -> str:
    wheel_records = [item for item in record["urls"] if item["filename"] == path.name]
    digest = sha256(path)
    if (
        (record["info"]["name"], record["info"]["version"]) != (name, version)
        or len(wheel_records) != 1
        or wheel_records[0]["packagetype"] != "bdist_wheel"
        or wheel_records[0]["yanked"]
        or wheel_records[0]["digests"]["sha256"] != digest
    ):
        raise ValueError(f"PyPI record for {name} {version} does not match the tested wheel")
    return digest


def reconcile_pypi(paths: dict[str, Path], version: str, stage: Path | None, requirements: Path | None) -> None:
    pending = []
    requirements_lines = []
    for name, path in paths.items():
        api = f"https://pypi.org/pypi/{name}/{version}/json"
        record = fetch_record(api, wait_for_version=stage is None)
        if record is None:
            if stage is None:
                raise ValueError(f"Missing public PyPI version at {api}")
            pending.append(path)
            continue
        digest = verify_pypi_record(name, path, version, record)
        requirements_lines.append(f"{name}=={version} --hash=sha256:{digest}")
        print(f"- [PyPI {name} {version}](https://pypi.org/project/{name}/{version}/) `{digest}`")
    if stage is not None:
        stage.mkdir()
        for path in pending:
            shutil.copyfile(path, stage / path.name)
        print(f"Staged {len(pending)} wheels for publication")
    if requirements is not None:
        requirements.write_text("\n".join(requirements_lines) + "\n", encoding="utf-8")


def reconcile_registry(version: str, metadata: Path, check_existing: Path | None) -> None:
    expected = json.loads(metadata.read_text(encoding="utf-8"))
    package = expected["packages"][0]
    if (
        expected["name"] != MCP_NAME
        or expected["version"] != version
        or len(expected["packages"]) != 1
        or package["identifier"] != "cloudwright-ai-mcp"
        or package["registryType"] != "pypi"
        or package["version"] != version
        or package["transport"]["type"] != "stdio"
    ):
        raise ValueError(f"server.json does not describe the Cloudwright MCP {version} wheel and stdio transport")
    url = f"https://registry.modelcontextprotocol.io/v0.1/servers/{quote(MCP_NAME, safe='')}/versions/{version}"
    record = fetch_record(url, wait_for_version=check_existing is None)
    if record is None:
        if check_existing is None:
            raise ValueError(f"Missing public MCP Registry version at {url}")
        check_existing.write_text("missing\n", encoding="utf-8")
        return
    server = record["server"]
    status = record["_meta"]["io.modelcontextprotocol.registry/official"]["status"]
    if status != "active" or any(server.get(field) != expected[field] for field in ("name", "version", "packages")):
        raise ValueError(f"Public MCP Registry version does not match {metadata} at {url}")
    if check_existing is not None:
        check_existing.write_text("matched\n", encoding="utf-8")
    print(f"[MCP Registry {version}]({url}) lists `{package['identifier']}` using stdio.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "verify", "pypi"):
        candidate = commands.add_parser(command)
        candidate.add_argument("--version", required=True)
        candidate.add_argument("--revision", required=True)
        candidate.add_argument("candidate", type=Path)
        if command == "inspect":
            candidate.add_argument("--frontend", type=Path, required=True)
        if command == "pypi":
            mode = candidate.add_mutually_exclusive_group(required=True)
            mode.add_argument("--stage", type=Path)
            mode.add_argument("--requirements", type=Path)
    registry = commands.add_parser("registry")
    registry.add_argument("version")
    registry.add_argument("metadata", type=Path)
    registry.add_argument("--check-existing", type=Path)
    arguments = parser.parse_args()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", arguments.version):
        parser.error("version must have three numeric components")
    if arguments.command == "registry":
        reconcile_registry(arguments.version, arguments.metadata, arguments.check_existing)
        return
    if not re.fullmatch(r"[0-9a-f]{40}", arguments.revision):
        parser.error("revision must be a full Git commit SHA")
    if arguments.command == "inspect":
        record_candidate(arguments.candidate, arguments.version, arguments.revision, arguments.frontend)
        return
    paths = verify_candidate(arguments.candidate, arguments.version, arguments.revision)
    if arguments.command == "pypi":
        reconcile_pypi(paths, arguments.version, arguments.stage, arguments.requirements)
    else:
        print(f"Verified four wheel digests at {arguments.revision}")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError) as error:
        sys.exit(f"Release verification failed: {error}")
