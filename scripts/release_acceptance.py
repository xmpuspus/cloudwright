"""Set the wheel acceptance inputs for the supported release lines."""

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CALM_VERSION = "1.75.0"
MCP_REVIEW_RESOURCE = "ui://cloudwright/review-change.html"
CALM_INPUTS = {
    "by-id.pattern.json": "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113",
    "by-id.relationships.json": "2c1db15e3fe1b4f252301b614bfa7618bc2458bcd524cb9b6d8aa2bad62999b5",
    "validator/package.json": "bc5ea11526946d8d0416f74bcd5ef44c3e723e58de774bed1cb138dab3751cce",
    "validator/package-lock.json": "23f04d04a012682acf70cd1d49b349dc98d1f2bb808f3e9df9e7568249da3f86",
}
CALM_SCHEMA_MAP = Path("packages/core/tests/fixtures/calm-import/mapping.json")
BASE_GROUPS = {
    "design": ("compare_providers", "design_architecture", "modify_architecture"),
    "cost": ("compare_provider_costs", "estimate_cost"),
    "validate": ("lint_architecture", "scan_terraform", "security_scan", "validate_compliance"),
    "analyze": ("analyze_blast_radius", "diff_architectures", "score_architecture"),
    "export": ("catalog_search", "export_architecture", "list_services"),
    "session": ("chat_create_session", "chat_delete_session", "chat_list_sessions", "chat_send"),
    "review": ("review_architecture", "review_change"),
    "compliance": ("scan_compliance_controls",),
    "plan": ("plan_infrastructure",),
    "migration": ("plan_migration", "verify_migration"),
}
C_GROUPS = {
    **BASE_GROUPS,
    "export": (*BASE_GROUPS["export"], "import_calm_architecture"),
    "migration": (*BASE_GROUPS["migration"], "import_migration_inventory"),
}
D_GROUPS = {**C_GROUPS, "cost": (*C_GROUPS["cost"], "compare_inference_costs", "reconcile_aws_focus")}
E_GROUPS = {**D_GROUPS, "history": ("get_history_record",), "patterns": ("get_approved_pattern",)}
RELEASE_GROUPS = {"1.11": BASE_GROUPS, "1.12": BASE_GROUPS, "1.13": C_GROUPS, "1.14": D_GROUPS, "2.0": E_GROUPS}


def release_line(version: str) -> str:
    line, _, patch = version.rpartition(".")
    if not re.fullmatch(r"[0-9]+", patch) or line not in RELEASE_GROUPS:
        raise ValueError(f"No installed wheel acceptance profile exists for Cloudwright {version}.")
    return line


def prepare_environment(version: str, staging: Path) -> dict[str, str]:
    line = release_line(version)
    if line == "1.11":
        return {}
    if line in {"1.13", "1.14", "2.0"} and not (ROOT / CALM_SCHEMA_MAP).is_file():
        raise ValueError("The tagged source has no CALM import fixture schema map.")

    for name, digest in CALM_INPUTS.items():
        source = ROOT / "examples" / "calm" / name
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise ValueError(f"The CALM acceptance input {name} does not match its approved digest.")
        target = staging / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    dependency = staging / "validator"
    subprocess.run(
        ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=dependency,
        check=True,
        timeout=300,
    )
    validator = dependency / "node_modules" / ".bin" / "calm"
    result = subprocess.run([str(validator), "--version"], check=True, timeout=20, capture_output=True, text=True)
    if result.stdout.strip() != CALM_VERSION:
        raise ValueError(f"The installed acceptance validator is not CALM {CALM_VERSION}.")

    env = {
        "CLOUDWRIGHT_CALM_BIN": str(validator),
        "CLOUDWRIGHT_CALM_PATTERN_FILE": str(staging / "by-id.pattern.json"),
        "CLOUDWRIGHT_CALM_PATTERN_SHA256": CALM_INPUTS["by-id.pattern.json"],
        "CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE": str(staging / "by-id.relationships.json"),
        "CLOUDWRIGHT_BROWSER_CALM_POLICY": "1",
    }
    if line in {"1.13", "1.14", "2.0"}:
        env["CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP"] = str(ROOT / CALM_SCHEMA_MAP)
    return env


def wheel_requirements(version: str, directory: Path) -> list[str]:
    line = release_line(version)
    requirements = []
    for name in ("cloudwright_ai", "cloudwright_ai_cli", "cloudwright_ai_web", "cloudwright_ai_mcp"):
        wheels = list(directory.glob(f"{name}-{version}-*.whl"))
        if len(wheels) != 1:
            raise ValueError(f"Expected exactly one {name} wheel for {version}.")
        if name == "cloudwright_ai_cli" and line != "1.11":
            requirements.append(f"cloudwright-ai-cli[tui] @ {wheels[0].resolve().as_uri()}")
        else:
            requirements.append(str(wheels[0]))
    if line != "1.11":
        requirements.append("pytest==8.4.2")
    return requirements


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--version", required=True)
    prepare.add_argument("--staging", required=True, type=Path)
    prepare.add_argument("--github-env", required=True, type=Path)
    install = commands.add_parser("install")
    install.add_argument("--version", required=True)
    install.add_argument("--wheels", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "install":
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "--isolated",
                "install",
                "--index-url",
                "https://pypi.org/simple",
                *wheel_requirements(args.version, args.wheels.resolve()),
            ],
            check=True,
        )
        return
    env = prepare_environment(args.version, args.staging.resolve())
    with args.github_env.open("a", encoding="utf-8") as stream:
        for name, value in env.items():
            stream.write(f"{name}={value}\n")


if __name__ == "__main__":
    main()
