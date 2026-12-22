#!/usr/bin/env python3
"""Record tested release distributions and compare them to public readbacks."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
import tomllib
from email.parser import BytesParser
from http.client import HTTPException
from pathlib import Path
from tarfile import TarError, TarFile
from tempfile import TemporaryDirectory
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
# The MCP Registry refuses a name that another character follows directly.
_OWNER_MARKER = re.compile(rf"(?<!\S)mcp-name: {re.escape(MCP_NAME)}(?!\S)")
_READBACK_DELAYS = (0, 1, 2, 4, 8, 16, 32, 64)
_PREFLIGHT_DELAYS = _READBACK_DELAYS[:6]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_paths(candidate: Path, version: str) -> dict[str, Path]:
    paths = {name: candidate / "wheels" / f"{name.replace('-', '_')}-{version}-py3-none-any.whl" for name in PACKAGES}
    if set(paths.values()) != set((candidate / "wheels").iterdir()):
        raise ValueError("Candidate must contain exactly the four Cloudwright wheels for the requested version")
    return paths


def sdist_paths(candidate: Path, version: str, *, required: bool = False) -> dict[str, Path]:
    directory = candidate / "sdists"
    if not directory.exists() and not required:
        return {}
    paths = {name: directory / f"{name.replace('-', '_')}-{version}.tar.gz" for name in PACKAGES}
    if not directory.is_dir() or set(paths.values()) != set(directory.iterdir()):
        raise ValueError("Candidate must contain exactly the four Cloudwright source distributions")
    return paths


def directory_bytes(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()
    }


def check_server_name(metadata: Path) -> None:
    """Refuse a release whose server.json names another server than the wheels and source archives do."""
    name = json.loads(metadata.read_text(encoding="utf-8"))["name"]
    if name != MCP_NAME:
        raise ValueError(f"{metadata.name} names {name}, but the packages must name {MCP_NAME}")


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
        if name == "cloudwright-ai-mcp" and not _OWNER_MARKER.search(metadata.get_payload()):
            raise ValueError(f"{path.name} is missing its package ownership marker")


def inspect_sdist(name: str, version: str, path: Path, frontend: dict[str, bytes]) -> None:
    root = path.name.removesuffix(".tar.gz") + "/"
    with TarFile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        files = [entry for entry in members if entry.isfile()]
        entries = {entry.name: entry for entry in files}
        expected = {"PKG-INFO", "pyproject.toml", *PACKAGES[name]}
        if len(entries) != len(files) or not all(root + entry in entries for entry in expected):
            raise ValueError(f"{path.name} has duplicate entries or is missing source build or package files")

        def read(entry: str) -> bytes:
            with archive.extractfile(entries[entry]) as stream:
                return stream.read()

        try:
            build = tomllib.loads(read(root + "pyproject.toml").decode()).get("build-system")
        except ValueError as error:
            raise ValueError(f"{path.name} has an invalid pyproject.toml") from error
        if (
            not isinstance(build, dict)
            or not isinstance(build.get("build-backend"), str)
            or not build["build-backend"]
            or not isinstance(build.get("requires"), list)
            or not all(isinstance(requirement, str) and requirement for requirement in build["requires"])
        ):
            raise ValueError(f"{path.name} has no valid pyproject.toml build configuration")
        metadata = BytesParser().parsebytes(read(root + "PKG-INFO"))
        if (metadata["Name"], metadata["Version"]) != (name, version):
            raise ValueError(f"{path.name} package metadata does not match {name} {version}")
        if name == "cloudwright-ai-web":
            generated = (root + "frontend/node_modules/", root + "frontend/dist/")
            if any(member.name.startswith(generated) for member in members):
                raise ValueError(f"{path.name} includes frontend build dependencies or duplicate output")
            prefix = root + STATIC
            packaged = {entry.removeprefix(prefix): read(entry) for entry in entries if entry.startswith(prefix)}
            if packaged != frontend:
                raise ValueError(f"{path.name} static assets differ from the locked frontend build")
        if name == "cloudwright-ai-mcp" and not _OWNER_MARKER.search(metadata.get_payload()):
            raise ValueError(f"{path.name} is missing its package ownership marker")


def candidate_manifest(
    paths: dict[str, Path], version: str, revision: str, *, sdists: dict[str, Path] | None = None
) -> dict:
    manifest = {
        "schema": 2 if sdists else 1,
        "version": version,
        "revision": revision,
        "wheels": {name: {"filename": path.name, "sha256": sha256(path)} for name, path in paths.items()},
    }
    if sdists:
        manifest["sdists"] = {name: {"filename": path.name, "sha256": sha256(path)} for name, path in sdists.items()}
    return manifest


def record_candidate(
    candidate: Path, version: str, revision: str, frontend: Path, *, require_sdists: bool = False
) -> None:
    paths = wheel_paths(candidate, version)
    sdists = sdist_paths(candidate, version, required=require_sdists)
    manifest = candidate_manifest(paths, version, revision, sdists=sdists)
    assets = directory_bytes(frontend)
    for name, path in paths.items():
        inspect_archive(name, version, path, assets)
    for name, path in sdists.items():
        inspect_sdist(name, version, path, assets)
    if candidate_manifest(paths, version, revision, sdists=sdists) != manifest:
        raise ValueError("Candidate distributions changed during archive inspection")
    (candidate / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Candidate distribution SHA-256 digests at `{revision}`\n")
    for wheel in manifest["wheels"].values():
        print(f"- `{wheel['sha256']}` `{wheel['filename']}`")
    for sdist in manifest.get("sdists", {}).values():
        print(f"- `{sdist['sha256']}` `{sdist['filename']}`")


def verify_candidate(
    candidate: Path, version: str, revision: str, *, require_sdists: bool = False
) -> tuple[dict[str, Path], dict[str, Path], dict[str, str]]:
    paths = wheel_paths(candidate, version)
    sdists = sdist_paths(candidate, version, required=require_sdists)
    recorded = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
    if candidate_manifest(paths, version, revision, sdists=sdists) != recorded:
        raise ValueError("Candidate bytes, version, or source revision differ from the tested manifest")
    digests = {item["filename"]: item["sha256"] for item in recorded["wheels"].values()}
    digests.update({item["filename"]: item["sha256"] for item in recorded.get("sdists", {}).values()})
    return paths, sdists, digests


def fetch_record(url: str, *, wait_for_version: bool, filenames: frozenset[str] = frozenset()) -> dict | None:
    delays = _READBACK_DELAYS if wait_for_version else _PREFLIGHT_DELAYS
    for delay in delays:
        time.sleep(delay)
        try:
            with urlopen(url, timeout=10) as response:
                record = json.load(response)
            if not isinstance(record, dict):
                raise ValueError(f"Expected an object in the response from {url}")
            if not filenames or delay == delays[-1] or filenames <= {entry["filename"] for entry in record["urls"]}:
                return record
        except HTTPError as exc:
            if exc.code == 404:
                if not wait_for_version or delay == delays[-1]:
                    return None
            elif exc.code not in {429, 500, 502, 503, 504} or delay == delays[-1]:
                raise
        except (URLError, ConnectionError, TimeoutError, HTTPException):
            if delay == delays[-1]:
                raise
    raise RuntimeError(f"Could not read {url}")


def verify_pypi_record(name: str, path: Path, version: str, record: dict, digest: str) -> None:
    records = [item for item in record["urls"] if item["filename"] == path.name]
    is_wheel = path.suffix == ".whl"
    kind = "wheel" if is_wheel else "source distribution"
    packagetype = "bdist_wheel" if is_wheel else "sdist"
    if (
        (record["info"]["name"], record["info"]["version"]) != (name, version)
        or len(records) != 1
        or records[0]["packagetype"] != packagetype
        or records[0]["yanked"] is not False
        or records[0]["digests"]["sha256"] != digest
    ):
        raise ValueError(f"PyPI record for {name} {version} does not match the tested {kind}")


def reconcile_pypi(
    paths: dict[str, Path],
    version: str,
    stage: Path | None,
    requirements: Path | None,
    *,
    sdists: dict[str, Path],
    digests: dict[str, str],
) -> None:
    pending = []
    requirements_lines = []
    for name, path in paths.items():
        api = f"https://pypi.org/pypi/{name}/{version}/json"
        pair = (path, sdists[name])
        filenames = frozenset(item.name for item in pair)
        verify_only = stage is None
        record = fetch_record(api, wait_for_version=verify_only, filenames=filenames if verify_only else frozenset())
        if record is None:
            if verify_only:
                raise ValueError(f"Missing public PyPI version at {api}")
            pending.extend(pair)
            continue
        if not isinstance(record.get("urls"), list):
            raise ValueError(f"PyPI returned no file list for {name} {version}")
        available = {item["filename"] for item in record["urls"]}
        if not available or available - filenames:
            raise ValueError(f"PyPI {name} {version} has files outside this release's tested artifacts")
        for item in pair:
            if item.name not in available and not verify_only:
                pending.append(item)
                continue
            digest = digests[item.name]
            verify_pypi_record(name, item, version, record, digest)
            if item == path:
                requirements_lines.append(f"{name}=={version} --hash=sha256:{digest}")
            print(f"- [PyPI {name} {version}](https://pypi.org/project/{name}/{version}/) `{item.name}` `{digest}`")
    if stage is not None:
        if stage.exists():
            raise FileExistsError(stage)
        with TemporaryDirectory(dir=stage.parent) as temporary:
            prepared = Path(temporary) / "pending"
            prepared.mkdir()
            for path in pending:
                staged = prepared / path.name
                shutil.copyfile(path, staged)
                if sha256(staged) != digests[path.name]:
                    raise ValueError(f"{path.name} differs from the tested manifest after staging")
            prepared.rename(stage)
        print(f"Staged {len(pending)} distributions for publication")
    if requirements is not None:
        requirements.write_text("\n".join(requirements_lines) + "\n", encoding="utf-8")


def reconcile_registry(version: str, metadata: Path, check_existing: Path | None) -> None:
    expected = json.loads(metadata.read_text(encoding="utf-8"))
    packages = expected["packages"]
    if not isinstance(packages, list) or len(packages) != 1:
        raise ValueError("server.json must describe one Cloudwright MCP package")
    package = packages[0]
    if (
        expected["name"] != MCP_NAME
        or expected["version"] != version
        or package["identifier"] != "cloudwright-ai-mcp"
        or package["registryType"] != "pypi"
        or package.get("registryBaseUrl") != "https://pypi.org"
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
            candidate.add_argument("--server", type=Path, required=True)
        if command != "pypi":
            candidate.add_argument("--require-sdists", action="store_true")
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
        check_server_name(arguments.server)
        record_candidate(
            arguments.candidate,
            arguments.version,
            arguments.revision,
            arguments.frontend,
            require_sdists=arguments.require_sdists,
        )
        return
    publishing = arguments.command == "pypi"
    paths, sdists, digests = verify_candidate(
        arguments.candidate,
        arguments.version,
        arguments.revision,
        require_sdists=publishing or arguments.require_sdists,
    )
    if publishing:
        reconcile_pypi(
            paths,
            arguments.version,
            arguments.stage,
            arguments.requirements,
            sdists=sdists,
            digests=digests,
        )
    else:
        print(f"Verified distribution digests at {arguments.revision}")


if __name__ == "__main__":
    try:
        main()
    except (HTTPException, KeyError, OSError, TarError, TypeError, ValueError) as error:
        sys.exit(f"Release verification failed: {error}")
