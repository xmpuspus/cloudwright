#!/usr/bin/env python3
"""Resolve local 1.x/2.x wheels and rehearse design and portable history rollback."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import venv
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.parser import Parser
from pathlib import Path

CLOUDWRIGHT = {"cloudwright-ai", "cloudwright-ai-cli", "cloudwright-ai-web", "cloudwright-ai-mcp"}
CORE = "cloudwright-ai"
CLI = "cloudwright-ai-cli"
MCP = "cloudwright-ai-mcp"
WEB = "cloudwright-ai-web"
CORE_EXTRAS = {
    "cli": {CORE, CLI},
    "web": {CORE, CLI, WEB},
    "mcp": {CORE, CLI, MCP},
    "all": CLOUDWRIGHT,
}


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_metadata(wheelhouse: Path, name: str, version: str):
    wheels = list(wheelhouse.glob(f"{name.replace('-', '_')}-{version}-*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"Expected one local wheel for {name} {version}, found {len(wheels)}")
    with zipfile.ZipFile(wheels[0]) as archive:
        metadata = next(path for path in archive.namelist() if path.endswith(".dist-info/METADATA"))
        headers = Parser().parsestr(archive.read(metadata).decode())
    if headers["Name"] != name or headers["Version"] != version:
        raise ValueError(f"Wheel metadata does not match {wheels[0].name}")
    return wheels[0], headers


def assert_companion_bounds(headers, distribution: str, version: str) -> None:
    requirements = headers.get_all("Requires-Dist", [])
    major = int(version.split(".")[0])
    relevant = [item for item in requirements if re.match(rf"^{distribution}\s*[<>~=]", item)]
    accepted = {f">={version}", f"<{major + 1}"}
    if len(relevant) != 1 or set(relevant[0][len(distribution) :].strip().split(",")) != accepted:
        raise ValueError(f"{headers['Name']} does not require {distribution}>={version},<{major + 1}")


def report_versions(path: Path) -> dict[str, str]:
    report = json.loads(path.read_text())
    return {
        item["metadata"]["name"].lower().replace("_", "-"): item["metadata"]["version"]
        for item in report["install"]
        if item["metadata"]["name"].lower().replace("_", "-") in CLOUDWRIGHT
    }


def install(
    python: Path, wheelhouse: Path, args: list[str], report: Path, log: Path, *, expected_failure: bool = False
) -> None:
    command = [
        str(python),
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "install",
        "--no-index",
        "--find-links",
        str(wheelhouse),
        "--report",
        str(report),
        *args,
    ]
    result = subprocess.run(command, text=True, capture_output=True, timeout=240)
    log.write_text(result.stdout + result.stderr)
    if expected_failure:
        if result.returncode == 0 or "ResolutionImpossible" not in result.stderr:
            raise ValueError(f"Expected the resolver to reject a mixed major set. See {log.name}")
    elif result.returncode:
        raise ValueError(f"Offline install failed. See {log.name}")


def run_python(python: Path, cwd: Path, args: list[str], log: Path) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "PYTHONPATH",
            "PYTHONHOME",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "GOOGLE_APPLICATION_CREDENTIALS",
        }
    }
    completed = subprocess.run(
        [str(python), *args],
        cwd=cwd,
        env=env | {"PYTHON_DOTENV_DISABLED": "1", "AWS_EC2_METADATA_DISABLED": "true"},
        capture_output=True,
        text=True,
        timeout=90,
    )
    log.write_text(completed.stdout + completed.stderr)
    if completed.returncode:
        raise ValueError(f"Compatibility step failed. See {log.name}")


def new_venv(directory: Path) -> Path:
    venv.EnvBuilder(with_pip=True).create(directory)
    return directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def check_extras(output: Path, wheelhouse: Path, version: str, extras: list[str]) -> None:
    targets = [(f"core-{extra}", f"{CORE}[{extra}]=={version}", CORE_EXTRAS.get(extra, {CORE})) for extra in extras]
    targets.append(("standalone-mcp", f"{MCP}=={version}", {CORE, CLI, MCP}))

    def check(target: tuple[str, str, set[str]]) -> None:
        label, requirement, expected = target
        case = output / "resolution" / label
        case.mkdir(parents=True)
        python = new_venv(case / "venv")
        report = case / "pip-report.json"
        install(python, wheelhouse, [requirement], report, case / "pip.log")
        if report_versions(report) != dict.fromkeys(expected, version):
            raise ValueError(f"{label} did not select the required exact Cloudwright wheel set")
        run_python(python, case, ["-m", "pip", "check"], case / "pip-check.log")
        if label == "standalone-mcp":
            run_python(python, case, ["-m", "cloudwright_cli", "mcp", "--help"], case / "entrypoint.log")

    with ThreadPoolExecutor(max_workers=3) as executor:
        for _ in executor.map(check, targets):
            pass


def compatibility_stage(stage: str, data: Path, version: str, source_design: Path) -> None:
    from cloudwright import __version__
    from cloudwright.spec import ArchSpec

    if __version__ != version:
        raise ValueError(f"Expected installed core {version}, found {__version__}")
    backup = data / "backup" / "legacy.yaml"
    source = data / "legacy-project" / "legacy.yaml"
    receipt = data / "compatibility.json"
    if stage == "legacy":
        from cloudwright.evolution import create_version

        spec = ArchSpec.from_file(source_design)
        if not spec.history:
            create_version(spec, description="Pre-upgrade design", author="compatibility-rehearsal")
        source.parent.mkdir()
        source.write_text(spec.to_yaml())
        backup.parent.mkdir()
        shutil.copyfile(source, backup)
        receipt.write_text(
            json.dumps(
                {
                    "legacy_version": version,
                    "source_digest": file_digest(source_design),
                    "legacy_digest": file_digest(backup),
                    "legacy_history": [record.version_id for record in spec.history],
                },
                indent=2,
            )
        )
        return

    prior = json.loads(receipt.read_text())
    if file_digest(backup) != prior["legacy_digest"] or file_digest(source) != prior["legacy_digest"]:
        raise ValueError("Source or pre-upgrade backup changed")
    if file_digest(source_design) != prior["source_digest"]:
        raise ValueError("Input design changed")
    if stage == "upgrade":
        from cloudwright.history import HistoryArchive, HistoryEvent, HistoryInputs, ProjectHistory, architecture_digest

        spec = ArchSpec.from_file(backup)
        if [entry.version_id for entry in spec.history] != prior["legacy_history"]:
            raise ValueError("Legacy architecture history did not survive the upgrade")
        project = "major-upgrade-rehearsal"
        scope = "compatibility"
        history = ProjectHistory(data / "upgraded-project" / "history.db", project)
        inputs = HistoryInputs(architecture=architecture_digest(spec))
        now = datetime.now(UTC)
        event = HistoryEvent(
            project=project,
            scope=scope,
            actor="compatibility-rehearsal",
            source="legacy-archive",
            kind="approval",
            observed_at=now - timedelta(seconds=2),
            inputs=inputs,
            design=spec,
        )
        approval = history.append(event, now=now)
        archive = history.export()
        portable = data / "backup" / "history.json"
        portable.write_text(archive.model_dump_json(indent=2))
        old_history = HistoryArchive.model_validate_json(portable.read_text())
        replay = ProjectHistory(data / "reimported-project" / "history.db", project)
        if replay.restore(old_history, now=now) != 1 or replay.restore(old_history, now=now) != 0:
            raise ValueError("Portable history did not restore idempotently")
        if replay.export().model_dump_json() != archive.model_dump_json():
            raise ValueError("Reimport changed recorded history")
        restored = replay.design(approval.digest)
        if architecture_digest(restored) != inputs.architecture:
            raise ValueError("Archived design did not reconstruct")
        (data / "reimported-project" / "recovered.yaml").write_text(restored.to_yaml())
        prior.update(candidate_version=version, history_digest=approval.digest, archive_digest=file_digest(portable))
    else:
        restored_path = data / "rollback-project" / "legacy.yaml"
        restored_path.parent.mkdir()
        shutil.copyfile(backup, restored_path)
        restored = ArchSpec.from_file(restored_path)
        reconstructed = ArchSpec.from_file(data / "reimported-project" / "recovered.yaml")
        if file_digest(restored_path) != prior["legacy_digest"] or restored != reconstructed:
            raise ValueError("Rollback changed the saved design or failed to reopen the reconstructed design")
        if [entry.version_id for entry in restored.history] != prior["legacy_history"]:
            raise ValueError("Rollback lost an architecture revision")
        if file_digest(data / "backup" / "history.json") != prior["archive_digest"]:
            raise ValueError("Rollback altered the retained portable history archive")
        prior["rollback_version"] = version
        prior["rollback_digest"] = file_digest(restored_path)
    receipt.write_text(json.dumps(prior, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--design", type=Path, required=True)
    parser.add_argument("--legacy-version", default="1.14.0")
    parser.add_argument("--candidate-version", default="2.0.0")
    parser.add_argument("--stage", choices=["legacy", "upgrade", "rollback"], help=argparse.SUPPRESS)
    options = parser.parse_args()
    evidence, design = options.evidence.resolve(), options.design.resolve()
    old, new = options.legacy_version, options.candidate_version
    if not re.fullmatch(r"1\.\d+\.\d+", old) or not re.fullmatch(r"2\.\d+\.\d+", new):
        parser.error("Select stable 1.x and 2.x wheel versions")
    if options.stage:
        compatibility_stage(options.stage, evidence, new if options.stage == "upgrade" else old, design)
        return 0
    if options.wheelhouse is None:
        parser.error("Supply a complete local --wheelhouse")
    wheelhouse = options.wheelhouse.resolve()
    evidence.mkdir(mode=0o700)
    inventory = {}
    extras = []
    sdk = []
    for version in (old, new):
        for name in sorted(CLOUDWRIGHT):
            wheel, metadata = wheel_metadata(wheelhouse, name, version)
            inventory[wheel.name] = file_digest(wheel)
            if name != CORE:
                assert_companion_bounds(metadata, CORE, version)
            if name == MCP:
                assert_companion_bounds(metadata, CLI, version)
                sdk.extend(item for item in metadata.get_all("Requires-Dist", []) if re.match(r"^mcp[><=]", item))
            if name == CORE and version == new:
                extras = sorted(metadata.get_all("Provides-Extra", []))
    if not CORE_EXTRAS.keys() <= set(extras) or len(sdk) != 2 or sdk[0] != sdk[1]:
        raise ValueError("Core extras or the independent MCP SDK constraint changed unexpectedly")
    (evidence / "wheel-digests.json").write_text(json.dumps(inventory, indent=2) + "\n")
    check_extras(evidence, wheelhouse, new, extras)

    upgrade_python = new_venv(evidence / "upgrade-venv")
    rollback_python = new_venv(evidence / "rollback-venv")
    script = str(Path(__file__).resolve())
    worker = [
        script,
        "--evidence",
        str(evidence),
        "--design",
        str(design),
        "--legacy-version",
        old,
        "--candidate-version",
        new,
    ]
    for label, python, requested, upgrades in (
        ("legacy", upgrade_python, old, []),
        ("upgrade", upgrade_python, new, ["--upgrade"]),
        ("rollback", rollback_python, old, []),
    ):
        report = evidence / f"{label}-pip.json"
        install(python, wheelhouse, [*upgrades, f"{CORE}[all]=={requested}"], report, evidence / f"{label}-pip.log")
        if report_versions(report) != dict.fromkeys(CLOUDWRIGHT, requested):
            raise ValueError(f"{label} unexpectedly mixed Cloudwright versions")
        run_python(python, evidence, ["-m", "pip", "check"], evidence / f"{label}-pip-check.log")
        run_python(python, evidence, [*worker, "--stage", label], evidence / f"{label}-compatibility.log")

    for label, requirements in (
        ("legacy-cli-modern-core", [f"{CLI}=={old}", f"{CORE}=={new}"]),
        ("modern-mcp-legacy-cli", [f"{MCP}=={new}", f"{CLI}=={old}"]),
    ):
        install(
            rollback_python,
            wheelhouse,
            ["--dry-run", "--ignore-installed", *requirements],
            evidence / f"{label}.json",
            evidence / f"{label}.log",
            expected_failure=True,
        )
    print(f"Rehearsed local {old} → {new} → {old} using {len(extras)} core extras and standalone MCP.")
    print(f"Evidence: {evidence}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
