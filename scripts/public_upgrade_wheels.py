"""Verify public 1.14 distributions and rehearse the upgrade with locked wheels."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from release_wheels import PACKAGES, reconcile_pypi, verify_candidate

ROOT = Path(__file__).resolve().parents[1]
REPO = "xmpuspus/cloudwright"
LEGACY = "1.14.0"
CURRENT = "2.0.0"
WORKFLOW = ".github/workflows/publish.yml"
PIP_DOWNLOAD = [
    sys.executable,
    "-m",
    "pip",
    "--isolated",
    "download",
    "--only-binary=:all:",
    "--index-url",
    "https://pypi.org/simple",
]


def read_command(args: list[str], problem: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, check=True, timeout=120, cwd=ROOT).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError(problem) from None


def release_run() -> tuple[str, int, int]:
    ref = f"refs/tags/v{LEGACY}^{{}}"
    result = read_command(
        ["git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", ref],
        f"The annotated public v{LEGACY} baseline tag is missing or unreadable.",
    )
    fields = result.strip().split()
    if len(fields) != 2 or fields[1] != ref or not re.fullmatch(r"[a-f0-9]{40}", fields[0]):
        raise ValueError(f"The public v{LEGACY} baseline tag did not resolve to one commit.")
    revision = fields[0]
    tag = f"v{LEGACY}"
    endpoint = (
        f"repos/{REPO}/actions/workflows/publish.yml/runs"
        f"?event=push&branch={tag}&head_sha={revision}&status=success&per_page=100"
    )
    runs = json.loads(read_command(["gh", "api", "--method", "GET", endpoint], "The legacy tag run could not be read."))
    matches = [
        (run["id"], run["run_attempt"])
        for run in runs["workflow_runs"]
        if run["head_sha"] == revision
        and run["head_branch"] == tag
        and run["path"].partition("@")[0] == WORKFLOW
        and run["event"] == "push"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and type(run["id"]) is int
        and run["id"] > 0
        and type(run["run_attempt"]) is int
        and run["run_attempt"] > 0
    ]
    if not matches or runs["total_count"] > 100:
        raise ValueError(f"No bounded, successful publication run was found for public Cloudwright {LEGACY}.")
    run_id, attempt = max(matches)
    return revision, run_id, attempt


def wheel_artifact(run_id: int, attempt: int) -> str:
    endpoint = f"repos/{REPO}/actions/runs/{run_id}/artifacts?per_page=100"
    listing = json.loads(
        read_command(["gh", "api", "--method", "GET", endpoint], "The legacy artifact list is unavailable.")
    )
    prefix = f"cloudwright-ci-distributions-{run_id}-"
    choices = []
    for artifact in listing["artifacts"]:
        name = artifact["name"]
        if not artifact["expired"] and name.startswith(prefix) and name[len(prefix) :].isdigit():
            artifact_attempt = int(name[len(prefix) :])
            if 0 < artifact_attempt <= attempt and name == f"{prefix}{artifact_attempt}":
                choices.append((artifact_attempt, name))
    if not choices or listing["total_count"] > 100:
        raise ValueError(f"The final Cloudwright {LEGACY} distribution manifest artifact is unavailable.")
    return max(choices)[1]


def collect_legacy(staging: Path, evidence: Path) -> None:
    revision, run_id, attempt = release_run()
    name = wheel_artifact(run_id, attempt)
    staging.mkdir(parents=True, exist_ok=True)
    candidate = staging / "legacy-artifact"
    read_command(
        ["gh", "run", "download", str(run_id), "--repo", REPO, "--name", name, "--dir", str(candidate)],
        f"The final Cloudwright {LEGACY} distribution manifest archive could not be downloaded.",
    )
    wheels, sdists, digests = verify_candidate(candidate, LEGACY, revision, require_sdists=True)
    evidence.mkdir(parents=True, exist_ok=True)
    reconcile_pypi(
        wheels, LEGACY, stage=None, requirements=evidence / "legacy-public-wheels.txt", sdists=sdists, digests=digests
    )
    shutil.copyfile(candidate / "manifest.json", evidence / "legacy-manifest.json")
    (evidence / "legacy-source.json").write_text(
        json.dumps(
            {"version": LEGACY, "tag_revision": revision, "run_id": run_id, "run_attempt": attempt, "artifact": name},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def verified_wheels(requirements: Path, directory: Path, version: str) -> dict[str, Path]:
    from release_wheels import sha256

    pattern = r"([a-z-]+)==([0-9.]+) --hash=sha256:([a-f0-9]{64})"
    digests = {}
    for line in requirements.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(pattern, line)
        if match is None or match[2] != version or match[1] in digests:
            raise ValueError(f"Invalid public requirements for release {version}.")
        digests[match[1]] = match[3]
    if digests.keys() != PACKAGES.keys():
        raise ValueError(f"Public release {version} does not have exactly four wheel hashes.")
    paths = {name: directory / f"{name.replace('-', '_')}-{version}-py3-none-any.whl" for name in PACKAGES}
    for name, path in paths.items():
        if sha256(path) != digests[name]:
            raise ValueError(f"The public {name} {version} wheel differs from its checked hash.")
    return paths


def check_candidate(staging: Path, evidence: Path, candidate: Path, revision: str) -> None:
    wheels, _, digests = verify_candidate(candidate, CURRENT, revision, require_sdists=True)
    local = staging / "candidate-evidence"
    local.mkdir(parents=True)
    shutil.copyfile(evidence / "legacy-public-wheels.txt", local / "legacy-public-wheels.txt")
    requirements = staging / "candidate-wheels.txt"
    requirements.write_text(
        "".join(f"{name}=={CURRENT} --hash=sha256:{digests[path.name]}\n" for name, path in wheels.items()),
        encoding="utf-8",
    )
    run_rehearsal(staging, local, candidate / "wheels", requirements, public=False)


def run_rehearsal(staging: Path, evidence: Path, current: Path, requirements: Path, *, public: bool = True) -> None:
    script = ROOT / "scripts" / "rehearse_major_upgrade.py"
    if not script.is_file():
        raise ValueError("The tagged 2.0 source does not include the upgrade rehearsal.")
    from rehearse_major_upgrade import wheel_metadata

    staging.mkdir(parents=True, exist_ok=True)
    wheelhouse = staging / "public-upgrade-wheelhouse"
    wheelhouse.mkdir()
    legacy_requirements = evidence / "legacy-public-wheels.txt"
    current_wheels = verified_wheels(requirements, current, CURRENT)
    name = "current-public-wheels.txt" if public else "current-candidate-wheels.txt"
    shutil.copyfile(requirements, evidence / name)
    subprocess.run(
        [*PIP_DOWNLOAD, "--no-deps", "--require-hashes", "--dest", str(wheelhouse), "-r", str(legacy_requirements)],
        check=True,
        timeout=300,
    )
    legacy_wheels = verified_wheels(legacy_requirements, wheelhouse, LEGACY)
    for path in current_wheels.values():
        shutil.copyfile(path, wheelhouse / path.name)

    _, metadata = wheel_metadata(wheelhouse, "cloudwright-ai", CURRENT)
    for paths, extras in ((legacy_wheels, ["all"]), (current_wheels, sorted(metadata.get_all("Provides-Extra", [])))):
        core = paths["cloudwright-ai"].resolve().as_uri()
        dependencies = [str(path) for name, path in paths.items() if name != "cloudwright-ai"]
        subprocess.run(
            [*PIP_DOWNLOAD, "--dest", str(wheelhouse), f"cloudwright-ai[{','.join(extras)}] @ {core}", *dependencies],
            check=True,
            timeout=480,
        )
    verified_wheels(legacy_requirements, wheelhouse, LEGACY)
    verified_wheels(requirements, wheelhouse, CURRENT)

    rehearsal = staging / "rehearsal"
    try:
        subprocess.run(
            [
                sys.executable,
                str(script),
                "--wheelhouse",
                str(wheelhouse),
                "--evidence",
                str(rehearsal),
                "--design",
                str(ROOT / "examples/change-review/base.yaml"),
                "--legacy-version",
                LEGACY,
                "--candidate-version",
                CURRENT,
            ],
            check=True,
            cwd=staging,
            env=os.environ
            | {
                "PYTHON_DOTENV_DISABLED": "1",
                "ANTHROPIC_API_KEY": "",
                "OPENAI_API_KEY": "",
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                "OPENAI_BASE_URL": "http://127.0.0.1:9",
                "AWS_EC2_METADATA_DISABLED": "true",
            },
            timeout=600,
        )
    finally:
        for pattern in ("*.json", "*.log", "resolution/*/*.json", "resolution/*/*.log"):
            for path in rehearsal.glob(pattern):
                target = evidence / path.relative_to(rehearsal)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect-legacy")
    candidate = commands.add_parser("check-candidate")
    candidate.add_argument("--candidate", type=Path, required=True)
    candidate.add_argument("--revision", required=True)
    rehearsal = commands.add_parser("rehearse")
    for command in (collect, candidate, rehearsal):
        command.add_argument("--staging", type=Path, required=True)
        command.add_argument("--evidence", type=Path, required=True)
    rehearsal.add_argument("--current-wheels", type=Path, required=True)
    rehearsal.add_argument("--current-requirements", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "collect-legacy":
            collect_legacy(args.staging.resolve(), args.evidence.resolve())
        elif args.command == "check-candidate":
            check_candidate(args.staging.resolve(), args.evidence.resolve(), args.candidate.resolve(), args.revision)
        else:
            run_rehearsal(
                args.staging.resolve(),
                args.evidence.resolve(),
                args.current_wheels.resolve(),
                args.current_requirements.resolve(),
            )
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Public Cloudwright {LEGACY} to {CURRENT} upgrade check failed: {error}\n")


if __name__ == "__main__":
    main()
