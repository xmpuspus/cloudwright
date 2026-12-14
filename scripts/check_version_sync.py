#!/usr/bin/env python3
"""Check synchronized release metadata or print a patch for the next version."""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
HATCH_VERSION = re.compile(r"""^(__version__|VERSION) *= *(['"])v?(?P<version>.+?)\2""", re.IGNORECASE | re.MULTILINE)
INIT_FILES = (
    "packages/core/cloudwright/__init__.py",
    "packages/cli/cloudwright_cli/__init__.py",
    "packages/web/cloudwright_web/__init__.py",
    "packages/mcp/cloudwright_mcp/__init__.py",
)
CORE_PROJECT = "packages/core/pyproject.toml"
DISTRIBUTIONS = {
    "core": "cloudwright-ai",
    "cli": "cloudwright-ai-cli",
    "web": "cloudwright-ai-web",
    "mcp": "cloudwright-ai-mcp",
}
CORE_EXTRAS = {
    "cli": {"cloudwright-ai-cli"},
    "web": {"cloudwright-ai-cli", "cloudwright-ai-web"},
    "mcp": {"cloudwright-ai-mcp"},
    "all": {"cloudwright-ai-cli", "cloudwright-ai-web", "cloudwright-ai-mcp"},
}
COMPANION_REQUIREMENTS = {
    "cli": ("cloudwright-ai",),
    "web": ("cloudwright-ai",),
    "mcp": ("cloudwright-ai", "cloudwright-ai-cli"),
}
SOURCE_FILES = (
    *INIT_FILES,
    CORE_PROJECT,
    *(f"packages/{pkg}/pyproject.toml" for pkg in COMPANION_REQUIREMENTS),
    "server.json",
)


class SourceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Marker:
    path: str
    label: str
    value: str
    distribution: str = ""
    companion: bool = False

    def expected(self, version: str) -> str:
        if self.companion:
            return f"{self.distribution}>={version},<{int(version.split('.')[0]) + 1}"
        if self.distribution:
            return f"{self.distribution}=={version}"
        return version

    def matches(self, version: str) -> bool:
        expected = self.expected(version)
        if not self.distribution:
            return self.value == expected
        actual_name, actual_ranges = split_requirement(self.value)
        expected_name, expected_ranges = split_requirement(expected)
        return actual_name == expected_name and actual_ranges == expected_ranges


def split_requirement(requirement: str) -> tuple[str, list[str]]:
    match = re.match(r"[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    if not match:
        return "", []
    name = re.sub(r"[-_.]+", "-", match[1]).lower()
    bounds = []
    for bound in requirement[match.end() :].split(","):
        clause = re.fullmatch(r"[ \t]*(==|>=|<=|!=|<|>)[ \t]*([0-9]+(?:\.[0-9]+){0,2})[ \t]*", bound)
        if clause is None:
            return name, []
        bounds.append(clause[1] + clause[2])
    return name, sorted(bounds)


def read_init_version(source: str, path: str) -> str:
    python_source = source.removeprefix("\ufeff")
    parsed = ast.parse(python_source, filename=path)
    assignments = [
        node.value
        for node in parsed.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
    ]
    if (
        len(assignments) != 1
        or not isinstance(assignments[0], ast.Constant)
        or not isinstance(assignments[0].value, str)
    ):
        raise SourceError(f"{path} must have one literal __version__ assignment")
    literal = ast.get_source_segment(python_source, assignments[0])
    if literal not in {f'"{assignments[0].value}"', f"'{assignments[0].value}'"}:
        raise SourceError(f"{path} must use one plain string for Hatch's version")
    mutations = [
        node
        for node in ast.walk(parsed)
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == "__version__"
    ]
    imports_version = any(
        (node.asname or node.name.split(".", 1)[0]) == "__version__"
        for node in ast.walk(parsed)
        if isinstance(node, ast.alias)
    )
    if len(mutations) != 1 or imports_version:
        raise SourceError(f"{path} cannot assign __version__ a second time or delete it")
    hatch = HATCH_VERSION.search(source.replace("\r\n", "\n").replace("\r", "\n"))
    if hatch is None or hatch["version"] != assignments[0].value:
        raise SourceError(f"{path} gives Hatchling a different version than the Python initializer")
    return assignments[0].value


def read_requirement(requirements: list[str], distribution: str, label: str) -> str:
    if not isinstance(requirements, list) or not all(isinstance(entry, str) for entry in requirements):
        raise SourceError(f"{label} dependencies must be an array of requirement strings")
    matches = [entry for entry in requirements if split_requirement(entry)[0] == distribution]
    if len(matches) != 1:
        raise SourceError(f"{label} must declare exactly one {distribution} dependency (found {len(matches)})")
    return matches[0]


def table(document: dict, name: str, path: str) -> dict:
    value = document.get(name)
    if not isinstance(value, dict):
        raise SourceError(f"{path} {name} must be a TOML table")
    return value


def collect_markers(sources: dict[str, str]) -> list[Marker]:
    markers = [Marker(path, "__version__", read_init_version(sources[path], path)) for path in INIT_FILES]
    metadata = {}
    for item in markers:
        _, package, initializer = item.path.split("/", 2)
        path = f"packages/{package}/pyproject.toml"
        document = tomllib.loads(sources[path])
        project = table(document, "project", path)
        build = table(document, "build-system", path)
        tool = table(document, "tool", path)
        version_source = table(table(tool, "hatch", path), "version", path)
        dynamic = project.get("dynamic")
        hatch_path = version_source.get("path")
        if project.get("name") != DISTRIBUTIONS[package]:
            raise SourceError(f"{path} must publish the distribution {DISTRIBUTIONS[package]}")
        if (
            build.get("build-backend") != "hatchling.build"
            or "version" in project
            or not isinstance(dynamic, list)
            or "version" not in dynamic
            or version_source.get("source", "regex") != "regex"
            or version_source.keys() - {"path", "source"}
            or not isinstance(hatch_path, str)
            or posixpath.normpath(hatch_path) != initializer
        ):
            raise SourceError(f"{path} must build the dynamic version from {initializer} with Hatchling")
        metadata[path] = project
    extras = metadata[CORE_PROJECT]["optional-dependencies"]
    if not isinstance(extras, dict):
        raise SourceError(f"{CORE_PROJECT} optional-dependencies must be a TOML table")
    for extra in sorted(extras.keys() | CORE_EXTRAS.keys()):
        expected = CORE_EXTRAS.get(extra, set())
        entries = extras.get(extra, [])
        if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
            raise SourceError(f"{CORE_PROJECT} extra [{extra}] must be an array of requirement strings")
        names = {split_requirement(entry)[0] for entry in entries}
        label = f"extra [{extra}]"
        for distribution in sorted(expected | {name for name in names if name.startswith("cloudwright-ai-")}):
            requirement = read_requirement(entries, distribution, f"{CORE_PROJECT} {label}")
            markers.append(Marker(CORE_PROJECT, label, requirement, distribution))

    for package, distributions in COMPANION_REQUIREMENTS.items():
        path = f"packages/{package}/pyproject.toml"
        entries = metadata[path]["dependencies"]
        for distribution in distributions:
            requirement = read_requirement(entries, distribution, path)
            markers.append(Marker(path, "dependency", requirement, distribution, companion=True))

    server = json.loads(sources["server.json"])
    matching_packages = [
        package
        for package in server["packages"]
        if package["identifier"] == DISTRIBUTIONS["mcp"] and package.get("registryType") == "pypi"
    ]
    if len(matching_packages) != 1:
        raise SourceError("server.json must list one cloudwright-ai-mcp package")
    markers.append(Marker("server.json", "server version", server["version"]))
    markers.append(Marker("server.json", "cloudwright-ai-mcp package version", matching_packages[0]["version"]))
    return markers


def validate(markers: list[Marker], version: str) -> None:
    if not isinstance(version, str) or re.fullmatch(VERSION, version) is None:
        raise SourceError(f"Expected a stable X.Y.Z version, found {version!r}")
    mismatches = [
        f"  {item.path} {item.label}: found {item.value!r}; expected {item.expected(version)!r}"
        for item in markers
        if not item.matches(version)
    ]
    if mismatches:
        raise SourceError("Version mismatch across the repo:\n" + "\n".join(mismatches))


def bump_patch(sources: dict[str, str], markers: list[Marker], version: str) -> str:
    if re.fullmatch(VERSION, version) is None:
        raise SourceError(f"Expected a stable X.Y.Z version, found {version!r}")
    updated = sources.copy()
    replacements = Counter(
        (item.path, item.value, item.expected(version)) for item in markers if item.path != "server.json"
    )
    for (path, old, new), expected_count in replacements.items():
        basic = re.escape(json.dumps(old, ensure_ascii=False))
        literal = re.escape(f"'{old}'")
        token = re.compile(f"{basic}|{literal}")
        updated[path], count = token.subn(lambda match: f"{match[0][0]}{new}{match[0][0]}", updated[path])
        if count != expected_count:
            raise SourceError(
                f"{path} does not have exactly {expected_count} unambiguous quoted occurrences of {old!r}"
            )
    server_source = sources["server.json"]
    server = json.loads(server_source)
    package = next(
        record
        for record in server["packages"]
        if record["identifier"] == DISTRIBUTIONS["mcp"] and record.get("registryType") == "pypi"
    )
    if server["version"] != version or package["version"] != version:
        server["version"] = package["version"] = version
        newline = "\r\n" if "\r\n" in server_source else "\n"
        updated["server.json"] = json.dumps(server, indent=2, ensure_ascii=False, allow_nan=False).replace(
            "\n", newline
        )
        if server_source.endswith("\n"):
            updated["server.json"] += newline
    validate(collect_markers(updated), version)
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for path, original in sources.items()
        for line in unified_diff(
            git_lines(original),
            git_lines(updated[path]),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def git_lines(text: str) -> list[str]:
    *lines, tail = text.split("\n")
    return [line + "\n" for line in lines] + ([tail] if tail else [])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("version", nargs="?", help="Expected version, optionally prefixed with v")
    mode.add_argument("--bump", metavar="VERSION", help="Print a validated git apply patch without editing files")
    arguments = parser.parse_args()
    try:
        sources = {}
        for path in SOURCE_FILES:
            with (ROOT / path).open(encoding="utf-8", newline="") as handle:
                sources[path] = handle.read()
        markers = collect_markers(sources)
        version = markers[0].value if arguments.version is None else arguments.version.removeprefix("v")
        validate(markers, version)
        if arguments.bump is not None:
            sys.stdout.write(bump_patch(sources, markers, arguments.bump.removeprefix("v")))
        else:
            print(f"All {len(markers)} version markers agree: {version}")
    except (KeyError, OSError, SourceError, SyntaxError, TypeError, ValueError) as error:
        print(f"check_version_sync: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
